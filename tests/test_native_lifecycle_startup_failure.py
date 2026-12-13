"""Offline checks for the installed startup-refusal witness. No processes are started."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import PurePosixPath
from types import SimpleNamespace
from typing import cast

import pytest

from tests import native_lifecycle_launch as launch
from tests import native_lifecycle_startup_failure as observer

LOCAL_PLATFORM = "windows-x64" if os.name == "nt" else "linux-x64"


def wire(kind, command, sequence, **fields):
    key = "seq" if kind == "request" else "request_seq"
    return {"kind": kind, "command": command, "sequence": sequence,
            "rawPayload": json.dumps({"type": kind, "command": command, key: sequence, **fields})}


def transcript(program, cwd, *, hosted=False):
    arguments = {"program": str(cwd / "dotnet") if hosted else str(program), "cwd": str(cwd),
                 "args": [str(program), "witness"] if hosted else ["witness"]}
    held = [
        {"kind": "startup", "processId": 9, "processStartTimeUtcTicks": 638000000000000000},
        wire("request", "initialize", 1),
        wire("response", "initialize", 10001, success=True),
        wire("response", "initialize", 1, success=True, body={"supportsConfigurationDoneRequest": True}),
        wire("request", "launch", 4, arguments=arguments),
        wire("response", "launch", 4, success=True),
        wire("request", "configurationDone", 5),
        {"kind": "configuration-refusal-held", "sequence": 5},
    ]
    return held, [*held, wire("response", "configurationDone", 5, success=False)]


@pytest.mark.parametrize("hosted", [False, True])
def test_refused_wire_binds_direct_or_dotnet_hosted_console_to_a_postgate_refusal(tmp_path, hosted):
    program = tmp_path / "Console.dll"
    held, final = transcript(program, tmp_path, hosted=hosted)
    assert observer.require_refused_wire(held, final, program, tmp_path, "witness", platform=LOCAL_PLATFORM) == 5


def test_windows_archive_binds_dotnet_exe_and_normalized_windows_paths():
    program = r"C:\Stage\Fixture.dll"
    cwd = r"C:\Stage"
    held, final = transcript(program, cwd)
    held[4] = final[4] = wire("request", "launch", 4, arguments={
        "program": r"C:\Program Files\dotnet\DOTNET.EXE",
        "args": [r"c:/stage/FIXTURE.dll", "witness"],
        "cwd": r"c:/stage/sub/..",
    })
    assert observer.require_refused_wire(held, final, program, cwd, "witness", platform="windows-x64") == 5


@pytest.mark.parametrize("platform", ["linux-x64", "linux-arm64", "macos-arm64", "macos-x64"])
@pytest.mark.parametrize("hosted", [False, True])
def test_posix_archive_requires_the_original_program_case_and_refusal(platform, hosted):
    cwd = PurePosixPath("/srv/Stage")
    program = cwd / "Fixture.dll"
    held, final = transcript(program, cwd, hosted=hosted)
    assert observer.require_refused_wire(
        held, final, program, cwd, "witness", platform=platform,
    ) == 5
    with pytest.raises(ValueError, match="did not acknowledge the staged console"):
        observer.require_refused_wire(
            held, final, cwd / "fixture.dll", cwd, "witness", platform=platform,
        )


def test_startup_rejects_an_unregistered_platform():
    cwd = PurePosixPath("/srv/Stage")
    program = cwd / "Fixture.dll"
    held, final = transcript(program, cwd)
    with pytest.raises(ValueError, match="Unknown startup capture platform"):
        observer.require_refused_wire(held, final, program, cwd, "witness", platform="macos-other")


@pytest.mark.parametrize("case", ["duplicate", "success", "wrong-request", "before-release", "different-target", "ran"])
def test_refused_wire_rejects_missing_or_contradictory_controlled_evidence(tmp_path, case):
    program = tmp_path / "Console.dll"
    held, final = transcript(program, tmp_path)
    if case == "duplicate":
        final.append(wire("response", "configurationDone", 6, success=False))
    elif case == "success":
        final[-1] = wire("response", "configurationDone", 5, success=0)
    elif case == "wrong-request":
        final[-1] = wire("response", "configurationDone", 6, success=False)
    elif case == "before-release":
        held = final.copy()
    elif case == "different-target":
        program = tmp_path / "Other.dll"
    else:
        final.append({"kind": "wire-event", "rawPayload": json.dumps({
            "seq": 9, "type": "event", "event": "process", "body": {"systemProcessId": 12},
        })})
    with pytest.raises(ValueError):
        observer.require_refused_wire(held, final, program, tmp_path, "witness", platform=LOCAL_PLATFORM)


@pytest.mark.parametrize("event", ["process", "continued", "stopped"])
def test_refused_wire_rejects_plain_events_showing_the_debuggee_started(tmp_path, event):
    program = tmp_path / "Console.dll"
    held, final = transcript(program, tmp_path)
    final.append({"kind": "event", "event": event})
    with pytest.raises(ValueError, match="actual debuggee or a completed launch"):
        observer.require_refused_wire(held, final, program, tmp_path, "witness", platform=LOCAL_PLATFORM)


def mcp_result(body, *, wheel=False):
    text = [{"type": "text", "text": json.dumps(body)}]
    result = {"isError": False, "content": text}
    if wheel:
        result["structuredContent"] = body
    return {"jsonrpc": "2.0", "id": 4, "result": result}


@pytest.mark.parametrize(("wheel", "state", "error"), [
    (False, "idle", "Configuration failed: the debugger refused the configurationDone request during startup."),
    (True, "initializing", "Configuration failed: None"),
])
def test_mcp_refusal_preserves_original_installed_result(wheel, state, error):
    reply = mcp_result({"error": error, "state": state}, wheel=wheel)
    assert observer.require_mcp_refusal(reply, 4) == error


@pytest.mark.parametrize("reply", [
    {"jsonrpc": "2.0", "id": 4, "error": {"message": "Configuration failed:"}},
    mcp_result({"state": "running", "data": {"success": True}}, wheel=True),
    mcp_result({"state": "idle", "error": "DEBUG_SESSION_NOT_FOUND"}),
    mcp_result({"state": "idle", "error": "Configuration failed: None", "data": {"success": True}}),
    {**mcp_result({"state": "idle", "error": "Configuration failed: None"}), "id": 5},
])
def test_mcp_failure_cannot_be_substituted_with_success_generic_error_or_another_reply(reply):
    with pytest.raises(ValueError):
        observer.require_mcp_refusal(reply, 4)


@pytest.mark.parametrize("data", [
    {"state": "running", "debuggeeAlive": False},
    {"state": "idle", "debuggeeAlive": True},
    {"state": "idle", "debuggeeAlive": False, "debuggeePid": 12},
    {"state": "idle", "debuggeeAlive": False, "processId": 12},
    {"state": "idle"},
])
def test_nominal_idle_or_no_debuggee_pid_does_not_hide_a_published_session(data):
    with pytest.raises(ValueError, match="live or unknown session"):
        observer.require_no_session({"state": "idle", "data": data})


def test_provisional_wheel_state_is_preserved_without_treating_it_as_idle():
    body = {"state": "initializing", "data": {"state": "initializing", "debuggeeAlive": False}}
    assert observer.require_no_session(body) == "initializing"


@pytest.mark.parametrize("case", [None, "forced", "no-eof", "residual", "remaining", "same-birth-root"])
def test_eof_requires_natural_exit_and_all_exact_previously_witnessed_lifetimes(case, monkeypatch):
    peer = {"pid": 10, "birth": 100.0}
    root = {"pid": 12, "birth": 101.5}
    adapter = {"pid": 13, "birth": 101.6}
    report = {"peer": peer, "root": root, "adapter": adapter, "newLifetimes": [root, adapter]}
    eof = {"stdout_eof": True, "exit_code": 0, "escalated": False, "residual_stdout": ""}
    remaining = []
    current = {12: root["birth"] if case == "same-birth-root" else root["birth"] + 1}
    monkeypatch.setattr(launch, "live", lambda pid, birth: current[pid] if current.get(pid) == birth else None)
    if case == "forced":
        eof["escalated"] = True
    elif case == "no-eof":
        eof["stdout_eof"] = False
    elif case == "residual":
        eof["residual_stdout"] = "unexpected"
    elif case == "remaining":
        remaining = [adapter]
    if case is None:
        observer.require_teardown(report, eof, remaining)
    else:
        with pytest.raises(ValueError):
            observer.require_teardown(report, eof, remaining)


def test_prepare_refuses_pre_released_gate(tmp_path):
    (tmp_path / observer.RELEASE).touch()
    inputs = launch.Inputs("native", "linux-x64", tmp_path / "mcp", [], tmp_path / "dap",
                          tmp_path / "Console.dll", tmp_path, tmp_path, "offline")
    with pytest.raises(ValueError, match="fresh"):
        observer.prepare(inputs, {})


@pytest.mark.parametrize("defect", [None, "success", "buffered-generic-refusal", "wrong-dap-release-code"])
def test_observer_releases_only_after_pinning_owned_adapter_and_retains_wheel_outcome(tmp_path, monkeypatch, defect):
    inputs = launch.Inputs("python", LOCAL_PLATFORM, tmp_path / "mcp", [], tmp_path / "dap",
                          tmp_path / "Console.dll", tmp_path, tmp_path, "offline")
    release = tmp_path / observer.RELEASE
    transcript_path = tmp_path / observer.TRANSCRIPT
    stages = {}
    peer = {"pid": 8, "birth": 100.0, "role": "peer"}
    adapter = {"pid": 9, "birth": 101.0, "role": "adapter", "parent": (8, 100.0), "image": str(inputs.debugger)}
    owned = SimpleNamespace(anchor=(8, 100.0), debugger=inputs.debugger, known={(8, 100.0): peer})

    def sample():
        if transcript_path.exists():
            owned.known[9, 101.0] = adapter

    owned.current = lambda pid: owned.known.get((pid, 101.0))

    def ancestry(identity):
        assert not release.exists()
        return identity == (9, 101.0)

    owned.sample = sample
    owned.ancestry = ancestry
    owned.remaining = lambda: list(owned.known.values())
    monkeypatch.setattr(launch, "live", lambda pid, birth: object() if (pid, birth) == (9, 101.0) else None)

    async def state_body(_peer):
        return {"state": "idle", "data": {"state": "idle", "debuggeeAlive": False}}

    monkeypatch.setattr(launch, "state_body", state_body)
    early_reply = mcp_result({"state": "initializing", "error": "Configuration failed: None"}, wheel=True)

    class ToolPeer:
        async def begin_tool(self, tool, request):
            assert tool == "start_debug" and request["pre_build"] is False
            held, self.final = transcript(inputs.program, tmp_path)
            held[0]["processStartTimeUtcTicks"] = 621355969010000000
            held[4] = self.final[4] = wire("request", "launch", 4, arguments=request)
            transcript_path.write_text("".join(json.dumps(row) + "\n" for row in held), encoding="utf-8")
            return 4

        async def await_response(self, _request):
            while not release.exists():
                await asyncio.sleep(.001)
            assert stages[observer.STAGE]["adapter"] == adapter
            code = release.read_text(encoding="ascii")
            message = f"Failed command 'configurationDone' : 0x{code}"
            dap_message = message if defect != "wrong-dap-release-code" else "Different release code"
            self.final[-1] = wire("response", "configurationDone", 5, success=False, message=dap_message)
            transcript_path.write_text("".join(json.dumps(row) + "\n" for row in self.final), encoding="utf-8")
            if defect == "buffered-generic-refusal":
                return early_reply
            if defect == "success":
                return mcp_result({"state": "running", "data": {"success": True}}, wheel=True)
            return mcp_result({"state": "initializing", "error": f"Configuration failed: {message}"}, wheel=True)

    run = observer.observe(inputs, cast(launch.Peer, ToolPeer()), cast(launch.Owned, owned),
                           inputs.program, tmp_path, stages)
    if defect is not None:
        reason = (
            "DAP refusal does not match the release code" if defect == "wrong-dap-release-code"
            else "actual configuration refusal"
        )
        with pytest.raises(ValueError, match=reason):
            asyncio.run(run)
    else:
        asyncio.run(run)
        report = stages[observer.STAGE]
        assert report["startupError"] == f"Configuration failed: Failed command 'configurationDone' : 0x{report['releaseCode']}"
        assert report["dapRefusalSequence"] == 5
