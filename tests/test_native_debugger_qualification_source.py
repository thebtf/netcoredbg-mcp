import json
import os
from pathlib import Path

import pytest

from . import native_debugger_qualification_source as source
from .installed_reference_consumer import PROTOCOL
from .native_install_runner import sha256
from .native_replacement_verify import frozen, save


@pytest.fixture
def linux_source_evidence(tmp_path, monkeypatch):
    expected = {
        "card": "NCD-007",
        "platform": "linux-x64",
        "host": "/installed/native/netcoredbg-mcp",
        "reference": "/installed/wheel/bin/netcoredbg-mcp",
        "stockAdapter": {"path": "/installed/stock/netcoredbg", "sha256": "1" * 64},
    }
    setup = {
        "argv": [expected["host"], "--legacy-compat", "setup", "--enc"],
        "code": 1,
        "stderr": "EnC setup requires Windows x64",
    }
    save(tmp_path / "inputs.json", expected)
    (tmp_path / "enc").mkdir()
    save(tmp_path / "enc/summary.json", {"card": "NCD-007", "noLiveTarget": True})
    save(tmp_path / "enc/enc-setup.json", setup)
    catalog = frozen("catalog")["catalog"]["tools"]
    queries = [
        {
            "request": {
                "params": {"name": name, "arguments": catalog[name]["inputSchema"]["properties"]}
            }
        }
        for name in source.source.ALL_TOOLS
        if name != "apply_code_change"
    ]
    monkeypatch.setattr(
        source.source,
        "success_rows",
        lambda *_, posix_stock: (
            queries, [], {"platformQualification": setup, "noLiveTarget": True}
        ),
    )
    return tmp_path, expected


def test_linux_live_edit_rejects_setup_only_evidence(linux_source_evidence):
    output, expected = linux_source_evidence
    with pytest.raises(ValueError, match="Missing paired Linux MCP live-edit capture"):
        source.replay(output, expected)


def write_linux_edit_side(output, inputs, side, *, without=None):
    path = output / "enc" / side
    path.mkdir()
    original = (Path(__file__).parent / "fixtures/NativeLiveEditApp/Program.cs").read_bytes()
    if not (output / "enc/Original.cs").exists():
        (output / "enc/Original.cs").write_bytes(original)
        save(
            output / "enc/linux-mcp-inputs.json",
            {
                **inputs,
                "fixtureSourceSha256": sha256(output / "enc/Original.cs"),
            },
        )
    final = (
        original
        if without != "source-integrity"
        else original.replace(b"return 17;", b"return 31;")
    )
    (path / "Final.cs").write_bytes(final)
    nonce = ("a" if side == "candidate" else "b") * 32
    pid, birth = (11 if side == "candidate" else 12), 1_700_000_000
    with (path / f"{nonce}.jsonl").open("w", encoding="utf-8") as journal:
        for phase in range(3):
            journal.write(f"{nonce} {pid} {birth * 10_000_000} {phase} 17\n")
    (path / f"{nonce}.before-edit.jsonl").write_bytes(b"")
    after_edit = f"{nonce} {pid} {birth * 10_000_000} 0 17\n" if without == "continued" else ""
    (path / f"{nonce}.after-edit.jsonl").write_text(after_edit, encoding="utf-8")
    project = f"/owned/enc/{side}/project"
    file = f"{project}/Program.cs"
    lines = original.decode("utf-8-sig").splitlines()
    breakpoint = next(i for i, line in enumerate(lines, 1) if "NCD041_CALL_SITE" in line)
    edit_line = next(i for i, line in enumerate(lines, 1) if "NCD041_EDIT_SITE" in line)
    stopped = {
        "state": "stopped",
        "data": {"state": "stopped", "debuggeePid": pid, "stopReason": "breakpoint"},
    }
    stack = {
        "state": "stopped",
        "data": {"frames": [{"name": "Program.Main", "source": file, "line": breakpoint}]},
    }
    refusal = (
        "Edit-and-Continue is unavailable; use a debugger with ncdbhook.dll and restart debugging."
        if side == "candidate"
        else (
            "ncdbhook.dll not found next to netcoredbg in /installed/stock. "
            "Run setup --enc and restart debugging."
        )
    )
    arguments: dict[str, object] = {"file": file}
    if without != "edit-input":
        arguments["edits"] = [
            {
                "start_line": edit_line,
                "end_line": edit_line,
                "new_text": lines[edit_line - 1].replace("return 17;", "return 31;"),
            }
        ]
    edit_body = (
        {"state": "stopped", "error": refusal}
        if without != "refusal"
        else {"state": "stopped", "data": {"success": True}}
    )
    operations = [
        (
            "start",
            "start_debug",
            {
                "program": f"{project}/bin/Debug/net8.0/NativeLiveEditApp.dll",
                "cwd": project,
                "pre_build": False,
                "stop_at_entry": False,
                "env": {"NCD041_EDIT_DIR": f"/owned/enc/{side}", "NCD041_EDIT_NONCE": nonce},
            },
            {"data": {"success": True}},
        ),
        ("before-edit-state-1", "get_debug_state", {}, stopped),
        ("before-edit-stack", "get_call_stack", {"levels": 1}, stack),
        ("edit", "apply_code_change", arguments, edit_body),
        ("after-edit-state-1", "get_debug_state", {}, stopped),
        ("after-edit-stack", "get_call_stack", {"levels": 1}, stack),
        ("finish", "continue_execution", {},
         {"state": "terminated", "exit_code": 3} if without == "exit-code" else {"state": "terminated"}),
    ]
    frames = []

    def push(direction, **frame):
        frames.append({"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **frame})})

    push("sent", id=1, method="initialize", params={"protocolVersion": PROTOCOL})
    push("received", id=1, result={"protocolVersion": PROTOCOL})
    push("sent", method="notifications/initialized")
    index = {}
    for key, (label, tool, arguments, body) in enumerate(operations, 2):
        index[label] = key
        push("sent", id=key, method="tools/call", params={"name": tool, "arguments": arguments})
        if label != "edit" or without != "edit-reply":
            push(
                "received", id=key, result={"content": [{"type": "text", "text": json.dumps(body)}]}
            )
    save(path / "frames.json", frames)
    save(
        path / "observation.json",
        {
            "side": side,
            "entry": inputs["host" if side == "candidate" else "reference"],
            "arguments": (["--legacy-compat"] if side == "candidate" else [])
            + ["--project", project],
            "adapter": inputs["stockAdapter"],
            "nonce": nonce,
            "scenario": {
                "target": [pid, birth],
                "sourceAfterEditSha256": sha256(output / "enc/Original.cs"),
            },
            "calls": index,
            "eof": True,
            "forced": False,
            "peerExit": 0,
            "error": None,
            "cleanup": {
                "complete": True,
                "windowComplete": True,
                "remaining": [],
                "unidentifiedPids": [],
                "observed": [
                    {"image": inputs["stockAdapter"]["path"], "target": False},
                    {"pid": pid, "birth": birth, "target": True},
                ],
            },
        },
    )


def test_linux_live_edit_indexes_original_calls_on_both_sides(linux_source_evidence):
    output, inputs = linux_source_evidence
    for side in ("candidate", "reference"):
        write_linux_edit_side(output, inputs, side)
    profiles = source.replay(output, inputs)["profiles"]["apply_code_change"]
    assert {profile["id"] for profile in profiles} == {
        "tool:apply_code_change",
        "tool:apply_code_change/file",
        "tool:apply_code_change/edits",
    }
    for profile in profiles:
        left, right = (profile[name] for name in ("actual", "reference"))
        for side, evidence in (("candidate", left), ("reference", right)):
            (call,) = evidence["calls"]
            assert call["request"]["method"] == "tools/call"
            assert call["request"]["params"]["name"] == "apply_code_change"
            assert (
                call["request"]["params"]["arguments"]["file"]
                == f"/owned/enc/{side}/project/Program.cs"
            )
            assert call["request"]["id"] == call["response"]["id"]
            assert evidence["frames"] == f"source-edit/enc/{side}/frames.json"
        assert left["calls"][0]["response"] != right["calls"][0]["response"]


def test_linux_live_edit_requires_both_installed_peers(linux_source_evidence):
    output, inputs = linux_source_evidence
    write_linux_edit_side(output, inputs, "candidate")
    with pytest.raises(ValueError, match="Missing paired Linux MCP live-edit capture"):
        source.replay(output, inputs)


@pytest.mark.parametrize(
    ("missing", "error"),
    [
        ("edit-reply", "Incomplete inspection exchange"),
        ("edit-input", "omitted an input"),
        ("refusal", "did not preserve the stock-adapter refusal"),
        ("source-integrity", "still changed the fixture"),
        ("continued", "advanced the fixture while refusing live edit"),
        ("exit-code", "no ordered stop, refusal and normal exit"),
    ],
)
def test_linux_live_edit_rejects_incomplete_or_different_reference(
    linux_source_evidence, missing, error
):
    output, inputs = linux_source_evidence
    write_linux_edit_side(output, inputs, "candidate")
    write_linux_edit_side(output, inputs, "reference", without=missing)
    with pytest.raises(ValueError, match=error):
        source.replay(output, inputs)


@pytest.mark.parametrize("broken", [False, True])
def test_symbol_replay_requires_the_granted_roots_actual_declarations(tmp_path, broken):
    from .native_source_roots_runner import SYMBOL, locations, stage

    calls, fixtures = [], {}
    for tag in ("alpha", "beta"):
        root = tmp_path / f"root-{tag}"
        files = stage(root, tag)
        fixtures[str(root)] = files
        for kind in (None, "class", "method"):
            args = {"name": SYMBOL} if kind is None else {"name": SYMBOL, "kind": kind}
            expected = [dict(row, name=SYMBOL, kind="class") for row in locations(files)]
            if kind == "method" or (broken and tag == "beta" and kind == "class"):
                expected = []
            body = {"state": "idle", "data": {"project_root": str(root),
                    "count": len(expected), "results": expected}}
            calls.append({
                "request": {"params": {"name": "find_code_symbol", "arguments": args}},
                "rootsReply": {"result": {"roots": [{"uri": root.as_uri(), "name": root.name}]}},
                "response": {"result": {"content": [{"type": "text", "text": json.dumps(body)}]}},
            })
    platform = "windows-x64" if os.name == "nt" else "linux-x64"
    if broken:
        with pytest.raises(ValueError, match="Missing, changed or reordered source locations"):
            source.source.verify_symbol_rows(calls, fixtures, platform)
    else:
        source.source.verify_symbol_rows(calls, fixtures, platform)


def test_code_search_does_not_read_evidence_from_another_installed_pair(tmp_path):
    expected = {"card": "NCD-007", "jobId": 8, "packageSha256": "1" * 64}
    save(tmp_path / "inputs.json", {**expected, "packageSha256": "2" * 64})
    with pytest.raises(ValueError, match="different install"):
        source.replay(tmp_path, expected)


def test_integrated_source_does_not_accept_a_different_cards_enc_result(tmp_path):
    expected = {"card": "NCD-007", "jobId": 8, "packageSha256": "1" * 64}
    save(tmp_path / "inputs.json", expected)
    (tmp_path / "enc").mkdir()
    save(tmp_path / "enc/summary.json", {"card": "NCD-041", "noLiveTarget": True})
    with pytest.raises(ValueError, match="different qualification"):
        source.replay(tmp_path, expected)
