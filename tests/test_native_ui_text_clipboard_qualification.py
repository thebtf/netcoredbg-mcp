"""Data-only checks for NCD-006 provider replay. No peer or desktop is opened."""

import json
import os
import subprocess
from pathlib import Path, PureWindowsPath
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
    receiver = {"pid": 320, "processStartTicks": "621355968100000000", "hwnd": "4000", "sequence": 1,
                "target": "initial target", "sibling": "initial sibling", "keyEvents": 0,
                "textInputEvents": 0, "siblingChanges": 0, "exiting": False}
    facts["receiver"] = {"session": 2, "sample": receiver, "image": stamp["runtime"]["path"]}
    rows.insert(2, {"ownedReceiver": facts["receiver"]})
    rows[:0] = [{"initialize": {"protocolVersion": "2025-11-25"}},
                {"schemas": list(provider_schemas("native", True).items())}]
    rows.append({"exitedReceiver": {"pid": 320, "birth": "621355968100000000"}})
    identifier = 3
    for i, row in enumerate(rows):
        if row.get("method") == "tools/call":
            row["requestId"] = rows[i + 1]["requestId"] = identifier
            identifier += 1
        if "clipboard_witness" in row:
            row["birth"] = receiver["processStartTicks"]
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

    processes["observed"][0]["birth"] = 20
    inventory = stage / f"{key}-processes.json"
    inventory.write_text(json.dumps(processes), encoding="utf-8")
    with pytest.raises(ValueError, match="launch receiver not owned"):
        replay()
    processes["observed"][0]["birth"] = 10
    inventory.write_text(json.dumps(processes), encoding="utf-8")

    rows[-1]["exitedReceiver"]["pid"] += 1
    with pytest.raises(ValueError, match="missing launched receiver exit"):
        replay()


@pytest.mark.parametrize("defect", [None, "missing", "wrong-birth", "wrong-image"])
def test_restarted_write_receiver_must_match_its_own_inventory_entry(tmp_path, stamp, monkeypatch, defect):
    from . import native_ui_text_clipboard_qualification as qualification

    key, stage = "native-fallback-launch", tmp_path / "writes"
    stage.mkdir()
    image = stamp["runtime"]["path"]
    owner = {"image": image, "sample": {"pid": 320, "processStartTicks": "621355968100000000"}}
    restarted = {"pid": 321, "processStartTicks": "621355968200000000"}
    observed = [{"pid": 61, "image": stamp["profiles"]["fallback"]["entry"], "birth": 5},
                {"pid": 500, "image": stamp["debugger"], "birth": 6},
                {"pid": 320, "image": image, "birth": 10}]
    if defect != "missing":
        observed.append({"pid": 321, "image": stamp["debugger"] if defect == "wrong-image" else image,
                         "birth": 21 if defect == "wrong-birth" else 20})
    records = {"restart": {"request": {"requestId": 4}, "after": {"after": restarted}}}
    peer = {"pid": 61, "exit_code": 0, "forced": False, "remaining_observed_processes": 0}
    rows = [{"initialize": {"protocolVersion": qualification.PROTOCOL}}, {"schemas": []},
            {"exitedReceiver": {"pid": 321, "birth": restarted["processStartTicks"]}}]
    (stage / f"{key}.jsonl").write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    (stage / f"{key}-fields.json").write_text("{}", encoding="utf-8")
    (stage / f"{key}-exit.json").write_text(json.dumps({"peer": peer, "attached": None}), encoding="utf-8")
    monkeypatch.setattr(qualification, "provider_schemas", lambda *_: {})
    monkeypatch.setattr(qualification, "_replay_transport", lambda *_, **_kwargs: {4: 4})
    monkeypatch.setattr(qualification, "_replay_receiver", lambda *_: (owner, 1, 8))
    monkeypatch.setattr(qualification, "text", lambda *_: (records, {"processes": {"observed": observed}}))
    args = (tmp_path, "writes", key, "launch", "native", "fallback", stamp, None)
    if defect is None:
        events, _ = _replay_cell(*args)
        assert events["restart"]["after"]["after"] == restarted
    else:
        with pytest.raises(ValueError, match="restart receiver not owned"):
            _replay_cell(*args)


@pytest.mark.parametrize("defect", [None, "profile-root", "mismatched-root", "missing-root", "relative-root",
                                    "wrong-stage-root", "wrong-digest", "alive", "no-wait", "stage-remains"])
def test_native_attach_uses_the_verified_staged_image_and_its_own_retirement(tmp_path, stamp, defect):
    from .native_ui_text_clipboard_qualification import _replay_cleanup

    key = "native-attach"
    group = tmp_path / "writes"
    group.mkdir()
    stamp["debuggerSha256"] = "2" * 64
    stamp["profiles"]["primary"] = {"entry": stamp["profiles"]["fallback"]["entry"], "bridge": r"D:\run\FlaUIBridge.exe"}
    workspace, profile = rf"{stamp['work']}\writes\{key}", r"C:\Users\runneradmin\AppData\Local"
    recorded = {"profile-root": profile, "mismatched-root": profile, "missing-root": None,
                "relative-root": rf"writes\{key}"}.get(defect, workspace)
    adapter_root = {"profile-root": profile, "wrong-stage-root": r"D:\elsewhere",
                    "mismatched-root": workspace}.get(defect, workspace)
    adapter = {"pid": 500, "birth": 6.0,
               "image": rf"{adapter_root}\.native-passive-stage-{'a' * 32}\netcoredbg.exe",
               "sha256": "3" * 64 if defect == "wrong-digest" else stamp["debuggerSha256"]}
    owner = {"sample": {"pid": 320, "processStartTicks": "621355968100000000"}, "image": stamp["fixture"]["exe"]}
    observed = [{"pid": 61, "image": stamp["profiles"]["primary"]["entry"], "birth": 5.0}, adapter,
                {"pid": 501, "image": stamp["profiles"]["primary"]["bridge"], "birth": 7.0}]
    waits = [] if defect == "no-wait" else [{**adapter, "state": "alive" if defect == "alive" else "gone"}]
    exit_record = {"peer": {"pid": 61, "exit_code": 0, "forced": False, "remaining_observed_processes": 0},
                   "attached": {"pid": 320, "exitCode": 0},
                   "attachedAdapter": {**adapter, "stageRemoved": defect != "stage-remains"}}
    (group / f"{key}-exit.json").write_text(json.dumps(exit_record), encoding="utf-8")
    processes = {"observed": observed, "waits": waits}
    if recorded is not None:
        processes["stagingParent"] = recorded
    args = (group, key, "attach", "native", "primary", stamp, owner, processes, None)
    if defect in (None, "profile-root"):
        _replay_cleanup(*args)
    else:
        with pytest.raises(ValueError, match="staging parent|stock adapter|passive adapter"):
            _replay_cleanup(*args)


def test_disposable_profile_has_a_local_folder_before_staging_lookup(tmp_path, monkeypatch):
    from . import native_provider_fields as fields

    profile = tmp_path / "isolated"
    profile.mkdir()
    env = dict.fromkeys(("USERPROFILE", "LOCALAPPDATA", "TEMP"), str(profile))
    monkeypatch.setattr(fields.shutil, "which", lambda _: "pwsh")
    monkeypatch.setattr(fields.subprocess, "CREATE_NO_WINDOW", 0, raising=False)

    def lookup(command, **options):
        local = Path(options["env"]["USERPROFILE"]) / "AppData" / "Local"
        output = rb"C:\isolated\AppData\Local" if local.is_dir() else b""
        return subprocess.CompletedProcess(command, 0, output, b"")

    monkeypatch.setattr(fields.subprocess, "run", lookup)
    assert fields.staging_parent(env, tmp_path) == PureWindowsPath(r"C:\isolated\AppData\Local")


@pytest.mark.skipif(os.name != "nt", reason="the staging lookup is a Windows product path")
@pytest.mark.parametrize("has_pwsh", [True, False])
def test_staging_parent_is_measured_in_the_peer_environment(tmp_path, monkeypatch, has_pwsh):
    from . import native_provider_fields as fields

    monkeypatch.setenv("SystemRoot", str(tmp_path))
    inbox = tmp_path / "System32/WindowsPowerShell/v1.0/powershell.exe"
    inbox.parent.mkdir(parents=True)
    inbox.touch()
    shell = tmp_path / "pwsh.exe" if has_pwsh else inbox
    if has_pwsh:
        shell.touch()
    seen = {}

    def run(command, **options):
        seen.update(command=command, **options)
        return subprocess.CompletedProcess(command, 0, r"C:\Users\Élodie\AppData\Local".encode("utf-8"), b"")

    monkeypatch.setattr(fields.shutil, "which", lambda name: str(shell) if has_pwsh and name == "pwsh" else None)
    monkeypatch.setattr(fields.subprocess, "run", run)
    env = {"SystemRoot": r"C:\Windows", "WINDIR": r"C:\Windows", "PATH": rf"{tmp_path};C:\Windows\System32",
           "LOCALAPPDATA": rf"{tmp_path}\peer-home"}
    cwd = tmp_path / "fixture"
    cwd.mkdir()
    assert fields.staging_parent(env, cwd) == PureWindowsPath(r"C:\Users\Élodie\AppData\Local")
    assert seen["command"] == [str(shell), "-NoProfile", "-NonInteractive", "-Command",
                               fields.STAGING_PARENT_QUERY]
    assert seen["env"] is env and seen["cwd"] == cwd
    assert seen["stdin"] is subprocess.DEVNULL and seen["capture_output"] is True
    assert seen["creationflags"] == subprocess.CREATE_NO_WINDOW


@pytest.mark.skipif(os.name != "nt", reason="the staging lookup is a Windows product path")
@pytest.mark.parametrize("defect", ["missing", "failed", "stderr", "empty", "relative", "multiline",
                                    "trailing-space", "undecodable"])
def test_staging_parent_refuses_an_untrusted_lookup(tmp_path, monkeypatch, defect):
    from . import native_provider_fields as fields

    shell = tmp_path / "pwsh.exe"
    shell.write_bytes(b"")
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    monkeypatch.setattr(fields.shutil, "which", lambda name: None if defect == "missing" else str(shell))
    if defect == "missing":
        monkeypatch.setattr(fields.subprocess, "run", lambda *args, **kwargs: pytest.fail("no shell available"))
        with pytest.raises(ValueError, match="staging lookup shell is unavailable"):
            fields.staging_parent({"SystemRoot": str(tmp_path)}, tmp_path)
        return
    reply = {"failed": (1, b"", b"boom"), "stderr": (0, b"C:\\Users\\runneradmin\\AppData\\Local\r\n", b"warning"),
             "empty": (0, b"\r\n", b""), "relative": (0, b"AppData\\Local\r\n", b""),
             "multiline": (0, b"C:\\Users\\a\r\nC:\\Users\\b\r\n", b""),
             "trailing-space": (0, b"C:\\Users\\runneradmin\\AppData\\Local \r\n", b""),
             "undecodable": (0, b"\xff\xfe\r\n", b"")}.get(defect, (0, b"", b""))
    monkeypatch.setattr(fields.subprocess, "run", lambda command, **options: subprocess.CompletedProcess(
        command, *reply))
    with pytest.raises(ValueError, match="staging lookup|staging parent"):
        fields.staging_parent({"SystemRoot": r"C:\Windows"}, tmp_path)


@pytest.mark.parametrize("defect", [None, "missing", "foreign", "alternate-operation"])
def test_maintained_attach_replays_confirmed_retirement_with_the_original_write_refusal(defect):
    from .native_provider_fields import FIELD, MODE
    from .native_ui_text_clipboard_qualification import _require_passive_detach

    lifetime = {"retired": {"pid": 320, "exiting": False},
                "closed": {"pid": 320, "exiting": False}}
    tail = [
        {"method": "tools/call", "name": "ui_text", "requestId": 11,
         "arguments": {**FIELD, **MODE, "text": "after stop"}},
        {"name": "ui_text", "requestId": 11},
        {"retiredReceiver": lifetime["retired"]}, {"postCloseReceiver": lifetime["closed"]},
    ]
    if defect == "missing":
        tail = tail[2:]
    elif defect == "foreign":
        tail[-1] = {"postCloseReceiver": {"pid": 321, "exiting": False}}
    elif defect == "alternate-operation":
        tail[0]["name"] = tail[1]["name"] = "ui_read_text"
    if defect:
        with pytest.raises(ValueError, match="missing original passive detach"):
            _require_passive_detach(tail, "writes", "maintained-primary-attach", lifetime)
    else:
        _require_passive_detach(tail, "writes", "maintained-primary-attach", lifetime)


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
