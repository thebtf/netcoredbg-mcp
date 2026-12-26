"""Desktop-free checks for the NCD-037 lifecycle observer.

The stderr test runs only a console Python writer. No installed product, debugger, or
GUI fixture is launched.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from tests import native_lifecycle_launch as observer

HOSTED = {
    "GITHUB_ACTIONS": "true",
    "RUNNER_ENVIRONMENT": "github-hosted",
    "GITHUB_REPOSITORY": "thebtf/netcoredbg-mcp",
    "RUNNER_OS": "Linux",
    "RUNNER_ARCH": "X64",
    "GITHUB_SHA": "cafe",
}


def hosted(monkeypatch: pytest.MonkeyPatch, **overrides: str) -> None:
    for key in list(HOSTED):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(observer.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(observer.platform, "system", lambda: "Linux")
    for key, value in {**HOSTED, **overrides}.items():
        monkeypatch.setenv(key, value)


@pytest.mark.parametrize(("defect", "message"), [
    (None, None),
    ("external-parent", "owned stock adapter"),
    ("wrong-image", "owned stock adapter"),
    ("duplicate-module", "exactly one loaded"),
    ("no-module", "exactly one loaded"),
    ("wrong-module-path", "not the stock adjacent shim"),
    ("changed-module", "pinned stock bytes"),
    ("adapter-reuse", "adapter identity changed"),
    ("target-reparent", "fixture parent changed"),
])
def test_shim_selection_requires_live_adapter_module_evidence(tmp_path, monkeypatch, defect, message):
    from types import SimpleNamespace

    adapter_file = tmp_path / "netcoredbg.exe"
    adapter_file.write_bytes(b"original adapter")
    shim_file = tmp_path / "dbgshim.dll"
    shim_file.write_bytes(b"original shim")
    inputs = cast(observer.Inputs, SimpleNamespace(debugger=adapter_file, platform="windows-x64"))
    adapter_id, target_id = (41, 100.1), (42, 100.2)
    adapter = {"pid": 41, "birth": 100.1, "image": str(adapter_file), "role": "adapter", "parent": (40, 100.0)}
    target = {"pid": 42, "birth": 100.2, "role": "fixture", "parent": adapter_id}
    launch = {"pid": 42, "birth": 100.2, "osProcess": target}
    reads = []
    owned = cast(observer.Owned, SimpleNamespace(known={adapter_id: adapter, target_id: target},
                                                ancestry=lambda _: defect != "external-parent"))

    def live(pid, birth):
        if (pid, birth) == adapter_id:
            if defect == "adapter-reuse" and reads:
                return None
            image = tmp_path / "impostor" / adapter_file.name if defect == "wrong-image" else adapter_file
            return SimpleNamespace(pid=pid, exe=lambda: str(image))
        if (pid, birth) == target_id:
            return SimpleNamespace(ppid=lambda: 40 if defect == "target-reparent" and reads else 41)
        return None

    def modules(process, platform_key):
        reads.append((process.pid, platform_key))
        if defect == "wrong-module-path":
            foreign = tmp_path / "foreign" / shim_file.name
            foreign.parent.mkdir()
            foreign.write_bytes(shim_file.read_bytes())
            return [foreign]
        if defect == "changed-module":
            shim_file.write_bytes(b"different shim")
        if defect == "no-module":
            return []
        if defect == "duplicate-module":
            return [shim_file, shim_file]
        return [shim_file]

    monkeypatch.setattr(observer, "live", live)
    monkeypatch.setattr(observer, "loaded_shim_paths", modules, raising=False)
    baseline = {"adapterSha256": observer.sha256(adapter_file),
                "path": str(shim_file), "sha256": observer.sha256(shim_file)}
    if message is not None:
        with pytest.raises(ValueError, match=message):
            observer.observe_stock_shim(inputs, owned, launch, baseline)
        return

    proof = observer.observe_stock_shim(inputs, owned, launch, baseline)
    assert reads == [(41, "windows-x64")]
    assert proof["module"] == {"path": str(shim_file), "sha256": baseline["sha256"]}
    assert proof["adapter"] == adapter and proof["target"] == {"pid": 42, "birth": 100.2}
    assert proof["selection"] == "stock-adjacent" and proof["alternateSelection"] == "not-exercised"


@pytest.mark.parametrize("foreign_pid", [False, True])
def test_windows_shim_snapshot_reads_only_owned_loader_rows(tmp_path, monkeypatch, foreign_pid):
    import ctypes
    from types import SimpleNamespace

    pid, handle = 41, 300
    adapter = tmp_path / "netcoredbg.exe"
    shim = tmp_path / "dbgshim.dll"
    rows = iter([(pid, adapter), (pid + int(foreign_pid), shim)])
    closed = []

    def snapshot(flags, process_id):
        assert (flags, process_id) == (8, pid)
        return handle

    def row_at(snapshot_handle, pointer):
        assert snapshot_handle == handle
        entry = pointer._obj
        assert entry.dwSize == ctypes.sizeof(entry)
        row = next(rows, None)
        if row is None:
            return False
        entry.th32ProcessID, path = row
        entry.szModule = path.name.upper()
        entry.szExePath = str(path)
        return True

    def close(snapshot_handle):
        closed.append(snapshot_handle)
        return True

    kernel = SimpleNamespace(CreateToolhelp32Snapshot=snapshot, Module32FirstW=row_at,
                             Module32NextW=row_at, CloseHandle=close)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_args, **_kwargs: kernel, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 18, raising=False)
    if foreign_pid:
        with pytest.raises(ValueError, match="belongs to another process"):
            observer.windows_shim_modules(pid)
    else:
        assert observer.windows_shim_modules(pid) == [shim]
    assert closed == [handle]


def test_linux_shim_witness_uses_only_executable_mappings():
    from types import SimpleNamespace

    process = SimpleNamespace(memory_maps=lambda **options: [
        SimpleNamespace(path="/tmp/data/libdbgshim.so", perms="r--p"),
        SimpleNamespace(path="/tmp/stock/libdbgshim.so", perms="r-xp"),
        SimpleNamespace(path="/tmp/stock/libdbgshim.so", perms="r-xp"),
        SimpleNamespace(path="/tmp/other/other.so", perms="r-xp"),
    ] if options == {"grouped": False} else [])
    assert observer.loaded_shim_paths(cast(observer.psutil.Process, process), "linux-x64") == [
        Path("/tmp/stock/libdbgshim.so"),
    ]


def test_only_the_released_stale_terminate_error_is_a_complete_failed_owner_observation():
    stale = (False, {"error": "netcoredbg process died — pending request cancelled", "state": "running"})
    assert observer.owner_termination_kind(stale, True, released=True) == "released-stale-error-after-exit"
    for result, exited, released in (
        (stale, False, True),
        (stale, True, False),
        ((False, {"error": "Debugger is unavailable.", "state": "running"}), True, True),
    ):
        with pytest.raises(ValueError):
            observer.owner_termination_kind(result, exited, released=released)


def test_attachment_sample_must_follow_the_request_on_the_same_process_lifetime():
    row = {"sequence": 2, "pid": 47, "startedUnixMs": 1_700_000_000_345}
    incarnation = (47, 1_700_000_000.345)
    observer.validate_attach_sample(row, 2, incarnation)
    for wrong in ({"sequence": 1}, {"pid": 48}, {"startedUnixMs": 1_700_000_007_000}, {"startedUnixMs": True}):
        with pytest.raises(ValueError):
            observer.validate_attach_sample({**row, **wrong}, 2, incarnation)


@pytest.mark.parametrize("observed, expected", [
    ((False, True, False), "observed-detached"),
    ((False, True, True), "still-attached"),
    ((False, False, False), "attach-not-observed"),
])
def test_continued_liveness_is_not_managed_detach_evidence(observed, expected):
    incarnation = (47, 1_700_000_000.345)
    samples = [{"sequence": index, "pid": incarnation[0], "startedUnixMs": 1_700_000_000_345,
                "debuggerAttached": state} for index, state in enumerate(observed, start=1)]
    assert observer.managed_attachment_transition(*samples, incarnation) == expected


def test_managed_detach_requires_three_fresh_samples_from_the_original_fixture():
    incarnation = (47, 1_700_000_000.345)
    facts = {"pid": incarnation[0], "startedUnixMs": 1_700_000_000_345}
    before = {**facts, "sequence": 1, "debuggerAttached": False}
    attached = {**facts, "sequence": 2, "debuggerAttached": True}
    after = {**facts, "sequence": 3, "debuggerAttached": False}
    for replacement in ({"sequence": 2}, {"pid": 48}, {"debuggerAttached": 0}, {"debuggerAttached": None}):
        with pytest.raises(ValueError):
            observer.managed_attachment_transition(before, attached, {**after, **replacement}, incarnation)
    with pytest.raises(ValueError, match="already being debugged"):
        observer.managed_attachment_transition({**before, "debuggerAttached": True}, attached, after, incarnation)


@pytest.mark.parametrize(("effect", "error"), [
    (None, None),
    ("debugger", "changed the target's managed debugger state"),
    ("state", "changed the MCP session state"),
    ("descendant", "created an observed peer descendant"),
])
def test_linux_attach_refusal_attests_the_original_fixture_and_idle_peer(tmp_path, monkeypatch, effect, error):
    from types import SimpleNamespace

    process = SimpleNamespace(pid=47, ppid=os.getpid, cmdline=list)
    birth = (process.pid, 1_700_000_000.345)
    checks = []
    calls = []
    known = {10: {"pid": 10, "birth": birth[1], "role": "peer"}}

    async def spawn(*_args):
        async def wait():
            return 0
        return SimpleNamespace(pid=process.pid, wait=wait)

    async def sample(directory, sequence, lifetime):
        assert directory == tmp_path / "attach-oracle"
        assert lifetime == birth
        checks.append(sequence)
        return {"sequence": sequence, "pid": lifetime[0], "debuggerAttached": effect == "debugger" and sequence == 2}

    async def call(name, arguments):
        calls.append(name)
        if name == "get_debug_state":
            return False, {"state": "running" if effect == "state" and "attach_debug" in calls else "idle"}
        assert (name, arguments) == ("attach_debug", {"process_id": process.pid})
        if effect == "descendant":
            known[11] = {"pid": 11, "birth": birth[1], "role": "adapter"}
        return False, {"error": "Attach failed."}

    monkeypatch.setattr(observer.shutil, "which", lambda _name: str(tmp_path))
    monkeypatch.setattr(observer, "child_environment", lambda *_args: {})
    monkeypatch.setattr(observer, "spawn", spawn)
    monkeypatch.setattr(observer, "live_pid_any", lambda _pid: process)
    monkeypatch.setattr(observer, "identity", lambda _process: birth)
    monkeypatch.setattr(observer, "live", lambda *_identity: process)
    monkeypatch.setattr(observer, "sample_sibling", sample)
    inputs = cast(observer.Inputs, SimpleNamespace(root=tmp_path, debugger=tmp_path, platform="linux-x64", peer="native"))
    owned = cast(observer.Owned, SimpleNamespace(names_program=lambda *_args: True, sample=lambda: [], known=known))
    peer = cast(observer.Peer, SimpleNamespace(call=call))
    stages = {}
    if error is not None:
        with pytest.raises(ValueError, match=error):
            asyncio.run(observer.attach_sibling(inputs, peer, owned, tmp_path, tmp_path, stages))
        return
    asyncio.run(observer.attach_sibling(inputs, peer, owned, tmp_path, tmp_path, stages))
    attach = stages["attach"]
    assert attach["route"] == "refused" and attach["afterRefusal"]["pid"] == process.pid
    assert checks == [1, 2] and calls == ["get_debug_state", "attach_debug", "get_debug_state"]


@pytest.mark.parametrize("difference", [None, "managedTransition", "stateAfterStop", "adapterExitedBeforeTarget", "remainingAttachScratch"])
def test_installed_idle_stop_is_not_a_substitute_for_detach_and_cleanup(difference):
    facts = {"managedTransition": "observed-detached", "stateAfterStop": {"state": "idle"},
             "adapterExitedBeforeTarget": True, "remainingAttachScratch": []}
    stopped = (False, {"state": "idle", "data": {"success": True}})
    if difference is None:
        observer.require_installed_passive_stop(facts, stopped)
    else:
        facts[difference] = {"managedTransition": "still-attached", "stateAfterStop": {"state": "running"},
                             "adapterExitedBeforeTarget": False, "remainingAttachScratch": ["owned"]}[difference]
        with pytest.raises(ValueError):
            observer.require_installed_passive_stop(facts, stopped)


@pytest.mark.parametrize(("pid", "delta", "private", "latency", "error"), [
    (47, 0.125, None, 200, None),
    (48, 0.125, None, 200, "original attached PID"),
    (47, 10, None, 200, "original-process reads"),
    (47, 0.125, 0, 200, "fabricated private bytes"),
    (47, 0.125, None, 1, "span the requested wait"),
])
def test_attached_memory_requires_original_pid_and_external_rss_bracket(pid, delta, private, latency, error):
    before = {"kind": "process.metric", "status": "PASS", "pid": 47,
              "value": {"working_set_mb": 31, "private_bytes_mb": None}}
    after = {"kind": "process.metric", "status": "PASS", "pid": pid,
             "value": {"working_set_delta_mb": delta, "private_bytes_delta_mb": private,
                       "action_latency_ms": latency}}
    reply = {"status": "PASS", "cleanup": {"status": "PASS"}, "cases": [{"transitions": [
        {"probes": {"before": [before], "after": [after]}}
    ]}]}
    args = reply, 47, 31 * 1024 * 1024, 31 * 1024 * 1024
    if error is None:
        observer.require_attached_memory(*args)
    else:
        with pytest.raises(ValueError, match=error):
            observer.require_attached_memory(*args)


def stop_frame(**fields):
    return {"jsonrpc": "2.0", "id": 9, **fields}


def stop_result(**body):
    return stop_frame(result={"isError": False, "content": [{"type": "text", "text": json.dumps(body)}]})


@pytest.mark.parametrize(("frames", "expected"), [
    ([], "eof-without-reply"),
    ([stop_frame(error={"code": 0, "message": "Request cancelled"})], "cancelled"),
    ([stop_frame(error={"code": -32000, "message": "Adapter died"})], "rpc-error"),
    ([stop_result(error="Cleanup unconfirmed", state="unknown")], "tool-refusal"),
    ([stop_result(success=True, state="idle")], "success"),
])
def test_stop_terminal_reply_does_not_infer_completion_from_eof_or_failure(frames, expected):
    assert observer.stop_overlap_reply(frames, 9)["kind"] == expected


@pytest.mark.parametrize("frames", [
    [stop_frame(id=8, error={"code": -32800, "message": "Request cancelled"})],
    [stop_result(success=True, state="running")],
    [stop_result(success=True, error="Cleanup unconfirmed", state="idle")],
    [stop_result(success=True, state="idle"), stop_result(success=True, state="idle")],
])
def test_stop_terminal_reply_refuses_wrong_or_contradictory_evidence(frames):
    with pytest.raises(ValueError):
        observer.stop_overlap_reply(frames, 9)


@pytest.mark.parametrize("before_release", [True, False])
def test_stop_samples_child_at_reply_not_at_stdout_eof(monkeypatch, before_release):
    from types import SimpleNamespace

    child = (37, 1700000000.0)
    proof = {} if before_release else {"releaseFrameCount": 1}
    state = {"childLive": True}
    reply = stop_result(success=True, state="idle")

    class Output:
        ready = True

        async def readline(self):
            if self.ready:
                self.ready = False
                return (json.dumps(reply) + "\n").encode()
            if before_release:
                proof["releaseFrameCount"] = len(peer.frames)
            state["childLive"] = False
            return b""

    def live(*incarnation):
        assert incarnation == child
        return object() if state["childLive"] else None

    monkeypatch.setattr(observer, "live", live)
    peer = cast(observer.Peer, SimpleNamespace(stdout=Output(), frames=[{"direction": "sent", "id": 9}]))
    asyncio.run(observer.drain_stop_frames(peer, 9, child, proof))
    assert proof["stopReplySample"] == {"requestId": 9, "frameIndex": 1, "child": child,
                                        "childGone": False, "releaseObserved": not before_release}


@pytest.mark.parametrize(("remaining", "repeated", "count", "error"), [
    ([], False, 1, None),
    ([], True, 0, None),
    ([{"pid": 47, "birth": 1_700_000_000.345, "role": "fixture"}], False, 0, "live owned descendants"),
    ([], True, 1, "unexpected forced root terminations"),
])
def test_owned_cleanup_requires_real_exit_and_idle_cleanup_cannot_claim_another_termination(remaining, repeated, count, error):
    reply = False, {"state": "idle", "data": {"action": "cleanup", "terminated": count, "complete": True,
                                              "remaining_owners": 0, "errors": []}}
    if error is None:
        observer.require_owned_cleanup(reply, remaining, repeated=repeated)
    else:
        with pytest.raises(ValueError, match=error):
            observer.require_owned_cleanup(reply, remaining, repeated=repeated)


def test_cleanup_scope_excludes_peer_helpers_but_keeps_launched_wrappers_and_orphans():
    peer = (12, 100.0)
    helper, interpreter, wrapper, adapter, target, child = ((pid, 101.0) for pid in range(13, 19))
    reused_parent_child = (19, 103.0)
    processes = {ident: {"parent": parent} for ident, parent in (
        (helper, peer), (interpreter, peer), (wrapper, interpreter), (adapter, wrapper), (target, adapter), (child, target),
        (reused_parent_child, (target[0], 102.0)),
    )}
    assert observer.cleanup_process_scope(processes, peer, (target, adapter), {peer, helper, interpreter}) == {
        wrapper, adapter, target, child,
    }


# ------------------------------------------------------------------ admission


def test_admission_requires_a_disposable_hosted_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("RUNNER_ENVIRONMENT", raising=False)
    with pytest.raises(ValueError, match="disposable GitHub-hosted runner"):
        observer.admit("linux-x64", "cafe")


def test_admission_refuses_self_hosted_before_anything_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hosted(monkeypatch, RUNNER_ENVIRONMENT="self-hosted")
    with pytest.raises(ValueError, match="disposable GitHub-hosted runner"):
        observer.admit("linux-x64", "cafe")


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"GITHUB_REPOSITORY": "other/netcoredbg-mcp"}, "does not belong"),
        ({"RUNNER_OS": "Windows"}, "are not linux-x64"),
        ({"RUNNER_ARCH": "ARM64"}, "are not linux-x64"),
        ({"GITHUB_SHA": "beef"}, "does not match the requested SHA"),
    ],
)
def test_admission_refuses_a_mismatched_job(
    monkeypatch: pytest.MonkeyPatch, overrides: dict[str, str], message: str
) -> None:
    hosted(monkeypatch, **overrides)
    with pytest.raises(ValueError, match=message):
        observer.admit("linux-x64", "cafe")


def test_admission_refuses_an_unsupported_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    hosted(monkeypatch)
    with pytest.raises(ValueError, match="Only windows-x64 and linux-x64"):
        observer.admit("macos-arm64", "cafe")


def test_admission_accepts_the_matching_hosted_job(monkeypatch: pytest.MonkeyPatch) -> None:
    hosted(monkeypatch)
    observer.admit("linux-x64", "cafe")


# ------------------------------------------------------------- facts contract


def facts(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "generation": "gen-1",
        "pid": 4242,
        "startedUnixMs": 1_700_000_000_000,
        "cwd": os.path.abspath(os.sep),
        "argv": ["dotnet", "NativePauseApp.dll", *observer.ARGUMENTS],
        "env": environment(),
    }
    base.update(overrides)
    return base


def line(payload: dict[str, object]) -> str:
    return observer.FACTS_PREFIX + json.dumps(payload)


def environment(**overrides: str | None) -> dict[str, str | None]:
    values: dict[str, str | None] = {
        name: f"value-{name}" for name in observer.FACT_ENVIRONMENT
    }
    values.update(overrides)
    return values


def test_parse_facts_selects_only_the_requested_generation() -> None:
    text = "\n".join(
        [
            "NATIVE_PAUSE_READY",
            line(facts(generation="gen-1")),
            "NATIVE_PAUSE_HEARTBEAT iteration=20",
            line(facts(generation="gen-2")),
            "",
        ]
    )
    found = observer.parse_facts(text, "gen-2")
    assert [item["generation"] for item in found] == ["gen-2"]


def test_parse_facts_ignores_ordinary_output() -> None:
    assert observer.parse_facts("NATIVE_PAUSE_READY\nNCD037_FACTS\n", "gen-1") == []


def test_parse_facts_rejects_a_malformed_line() -> None:
    with pytest.raises(ValueError, match="Malformed facts line"):
        observer.parse_facts(observer.FACTS_PREFIX + "{not json\r\n", "gen-1")


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"pid": 0}, "no positive PID"),
        ({"pid": "4242"}, "no positive PID"),
        ({"startedUnixMs": None}, "no process start time"),
        ({"cwd": "relative/dir"}, "no absolute current directory"),
        ({"argv": []}, "no argv"),
        ({"env": {"NCD037_ENV_A": "a"}}, "outside the fixed contract"),
        ({"env": {**{n: "v" for n in observer.FACT_ENVIRONMENT}, "PATH": "/usr/bin"}}, "outside"),
        ({"env": {name: 7 for name in observer.FACT_ENVIRONMENT}}, "neither a string nor null"),
        ({"generation": ""}, "Empty generation"),
    ],
)
def test_validate_facts_rejects_a_broken_contract(
    overrides: dict[str, object], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        observer.validate_facts(facts(**overrides))


def test_validate_facts_rejects_extra_fields() -> None:
    with pytest.raises(ValueError, match="Unexpected facts fields"):
        observer.validate_facts(facts(surprise=1))


# ------------------------------------------------------------- observation


def test_compare_observation_accepts_the_requested_launch(tmp_path: Path) -> None:
    program = tmp_path / "NativePauseApp.dll"
    problems = observer.compare_observation(
        facts(cwd=str(tmp_path)),
        {
            "cwd": str(tmp_path),
            "program": program,
            "env": {
                "NCD037_ENV_A": "value-NCD037_ENV_A",
                "NCD037_ENV_B": "value-NCD037_ENV_B",
                "NCD037_ENV_C": "value-NCD037_ENV_C",
            },
        },
    )
    assert problems == []


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"cwd": "/somewhere/else"}, "is not the requested"),
        (
            {"argv": ["dotnet", "Other.dll", *observer.ARGUMENTS]},
            "does not start the owned fixture",
        ),
        ({"argv": ["dotnet", "NativePauseApp.dll", "wrong"]}, "argv tail"),
        (
            {"env": {"NCD037_ENV_A": "x", "NCD037_ENV_B": "y", "NCD037_ENV_C": "z"}},
            "NCD037_ENV_A is",
        ),
    ],
)
def test_compare_observation_names_each_mismatch(
    tmp_path: Path, overrides: dict[str, object], message: str
) -> None:
    expected = {
        "cwd": str(tmp_path),
        "program": tmp_path / "NativePauseApp.dll",
        "env": {name: f"value-{name}" for name in observer.FACT_ENVIRONMENT},
    }
    program = expected["program"]
    argv = ["dotnet", "NativePauseApp.dll", *observer.ARGUMENTS]
    payload = facts(**{"cwd": str(tmp_path), "argv": argv, **overrides})
    problems = observer.compare_observation(payload, {**expected, "program": program})
    assert any(message in problem for problem in problems)


def test_same_program_treats_the_apphost_and_assembly_as_one_target() -> None:
    assert observer.same_program("/app/NativePauseApp.exe", "/app/NativePauseApp.dll")
    assert not observer.same_program("/app/NativePauseApp.dll", "/app/Other.dll")


# ----------------------------------------------------------------- redaction


def test_redaction_accepts_names_and_counts_without_values() -> None:
    metadata = {
        "source": "project-launch-profile",
        "profile": observer.PROFILE_NAME,
        "variableNames": sorted(observer.ARMED_ENVIRONMENT),
        "appliedCount": len(observer.ARMED_ENVIRONMENT),
    }
    reply = {"success": True, "launchEnvironment": metadata}
    assert observer.redaction_problems(reply, metadata, facts()["env"]) == []


def test_redaction_reports_an_absent_value_in_the_reply() -> None:
    reply = {"success": True, "warning": f"applied {observer.TOOL_VALUE_B}"}
    problems = observer.redaction_problems(reply, None, facts()["env"])
    assert any("quotes the environment value" in problem for problem in problems)


def test_redaction_reports_a_leaked_ambient_canary() -> None:
    observed = dict(facts()["env"])
    problems = observer.redaction_problems(
        {"success": True}, None, {**observed, "NCD037_ENV_C": observer.CANARY_VALUE}
    )
    assert any("outside the fixed three-name contract" in problem for problem in problems)


def test_redaction_reports_wrong_metadata_names_and_counts() -> None:
    metadata = {"variableNames": ["NCD037_ENV_A"], "appliedCount": 1}
    problems = observer.redaction_problems({"success": True}, metadata, facts()["env"])
    assert any("names" in problem for problem in problems)
    assert any("counts" in problem for problem in problems)


def test_missing_metadata_is_a_per_peer_difference_not_a_leak() -> None:
    # The native legacy route returns no launch metadata; that is recorded, not invented.
    assert observer.launch_metadata({"success": True, "program": "x"}) is None
    assert observer.launch_metadata({"data": {"success": True}}) is None


def test_metadata_is_read_from_either_peers_field_spelling() -> None:
    legacy = {"data": {"success": True, "launch_environment": {"variable_names": ["A"]}}}
    modern = {
        "kind": "start_debug_success",
        "launchEnvironment": {"variableNames": ["A"], "appliedCount": 1},
    }
    for body in (legacy, modern):
        metadata = observer.launch_metadata(body)
        assert metadata is not None
        assert observer.metadata_names(metadata) == ["A"]


# ------------------------------------------------------------- reply shapes


def test_payload_unwraps_a_legacy_reply() -> None:
    body = {"state": "running", "data": {"success": True, "program": "x"}}
    reply = {
        "isError": False,
        "structuredContent": body,
        "content": [{"type": "text", "text": json.dumps(body)}],
    }
    is_error, parsed = observer.payload(reply)
    assert is_error is False
    assert observer.data_of(parsed) == {"success": True, "program": "x"}


@pytest.mark.parametrize("mirror", [{"state": "running", "data": {"success": True}},
                                    {"state": "idle", "data": {"success": 1}}])
def test_payload_envelopes_disagreeing_mirrors_are_rejected(mirror) -> None:
    with pytest.raises(ValueError, match="disagree"):
        observer.payload(
            {
                "isError": False,
                "structuredContent": {"state": "idle", "data": {"success": True}},
                "content": [{"type": "text", "text": json.dumps(mirror)}],
            }
        )


def test_launch_environment_redaction_decodes_each_text_block():
    result = {"structuredContent": {"state": "running"}, "content": [
        {"type": "text", "text": "Started"},
        {"type": "text", "text": r'{"value":"ncd037\u002dtool\u002db"}'},
    ]}
    with pytest.raises(ValueError, match="raw launch reply exposed"):
        observer.tool_payload("start_debug", result)


def test_refusal_is_recognized_in_both_envelopes() -> None:
    assert observer.refusal_of(True, {"kind": "start_debug_launch_profile_invalid"})
    assert observer.refusal_of(False, {"error": "Launch profile 'x' not found", "state": "idle"})
    assert observer.refusal_of(False, {"success": False, "error": "nope"}) == "nope"
    assert observer.refusal_of(False, {"success": True, "program": "x"}) is None


def test_state_event_reads_a_string_or_a_lifecycle_object() -> None:
    assert observer.state_event({"state": "idle"}) == "idle"
    assert observer.state_event({"state": {"event": "running"}}) == "running"
    assert observer.state_event({}) is None


def test_launch_request_uses_the_released_snake_case_surface(tmp_path: Path) -> None:
    request = observer.launch_request(tmp_path / "p.dll", tmp_path, "gen")
    assert set(request) == {
        "program",
        "cwd",
        "args",
        "env",
        "launch_profile",
        "pre_build",
        "stop_at_entry",
    }
    assert request["pre_build"] is False
    assert request["env"][observer.GENERATION_VARIABLE] == "gen"


def test_launch_request_saves_the_staged_project_without_building_it(tmp_path: Path) -> None:
    request = observer.launch_request(tmp_path / "p.dll", tmp_path, "gen", project=tmp_path)
    assert request["pre_build"] is False
    assert request["build_project"] == str(tmp_path / observer.PROJECT_FILE)
    assert request["build_configuration"] == observer.BUILD_CONFIGURATION
    assert observer.restart_request(False) == {"rebuild": False}
    assert observer.restart_request(True) == {"rebuild": True}


# -------------------------------------------------------------------- staging


def fixture(tmp_path: Path) -> Path:
    directory = tmp_path / "fixture"
    directory.mkdir()
    (directory / observer.PROJECT_FILE).write_text(
        '<Project Sdk="Microsoft.NET.Sdk">\n  <PropertyGroup>\n'
        "    <TargetFramework>net8.0</TargetFramework>\n"
        "  </PropertyGroup>\n</Project>\n",
        encoding="utf-8",
    )
    (directory / observer.PROJECT_SOURCE).write_text("// owned fixture\n", encoding="utf-8")
    return directory


def built(tmp_path: Path) -> Path:
    source = tmp_path / "build"
    source.mkdir()
    (source / "NativePauseApp.dll").write_bytes(b"assembly")
    (source / "NativePauseApp.runtimeconfig.json").write_text("{}", encoding="utf-8")
    return source / "NativePauseApp.dll"


def test_stage_project_places_the_buildable_fixture_inside_the_peer_project(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    staged, project_file = observer.stage_project(built(tmp_path), project, fixture(tmp_path))
    assert project_file == project / observer.PROJECT_FILE
    assert project_file.is_file()
    assert (project / observer.PROJECT_SOURCE).is_file()
    assert staged == observer.build_output(project)
    assert staged.is_file()
    assert (staged.parent / "NativePauseApp.runtimeconfig.json").is_file()


def test_stage_project_refuses_a_missing_runtime_config(tmp_path: Path) -> None:
    program = tmp_path / "NativePauseApp.dll"
    program.write_bytes(b"assembly")
    project = tmp_path / "project"
    project.mkdir()
    with pytest.raises(ValueError, match="Missing owned prerequisite"):
        observer.stage_project(program, project, fixture(tmp_path))


def test_stage_project_refuses_a_fixture_without_its_project_or_source(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(ValueError, match="Missing owned prerequisite"):
        observer.stage_project(built(tmp_path), project, empty)


def test_mark_project_revision_changes_the_staged_version_only(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    source = fixture(tmp_path)
    observer.stage_project(built(tmp_path), project, source)
    original = (source / observer.PROJECT_FILE).read_text(encoding="utf-8")
    staged = observer.mark_project_revision(project, "1.0.4242")
    text = staged.read_text(encoding="utf-8")
    assert "<Version>1.0.4242</Version>" in text
    assert "<Version>" not in original
    observer.mark_project_revision(project, "1.0.4343")
    assert (project / observer.PROJECT_FILE).read_text(encoding="utf-8").count("<Version>") == 1


def test_artifact_reports_the_bytes_the_launch_runs(tmp_path: Path) -> None:
    path = tmp_path / "NativePauseApp.dll"
    path.write_bytes(b"assembly")
    first = observer.artifact(path)
    assert first["sha256"] == observer.sha256(path)
    assert first["size"] == len(b"assembly")
    path.write_bytes(b"assembly-v2")
    assert observer.artifact(path)["sha256"] != first["sha256"]


def test_artifact_refuses_a_missing_assembly(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="staged assembly is missing"):
        observer.artifact(tmp_path / "absent.dll")


# ------------------------------------------------------ private child environment


def environment_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    root = tmp_path / "root"
    root.mkdir()
    entry = tmp_path / "peer"
    debugger = tmp_path / "netcoredbg"
    dotnet = tmp_path / "dotnet-home" / "dotnet"
    dotnet.parent.mkdir()
    for name in (
        "APPDATA",
        "LOCALAPPDATA",
        "USERPROFILE",
        "HOME",
        "NUGET_PACKAGES",
        "ProgramW6432",
        "ProgramFiles",
    ):
        monkeypatch.setenv(name, str(tmp_path / "operator" / name))
    monkeypatch.setenv("TEMP", str(tmp_path / "operator" / "temp"))
    return observer.child_environment(root, entry, debugger, dotnet)


def test_child_environment_redirects_every_user_state_path_inside_the_owned_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = environment_for(tmp_path, monkeypatch)
    assert env["DOTNET_ADD_GLOBAL_TOOLS_TO_PATH"] == "false"
    root = (tmp_path / "root").resolve()
    operator = (tmp_path / "operator").resolve()
    for name in (
        "HOME",
        "USERPROFILE",
        "TEMP",
        "TMP",
        "TMPDIR",
        "APPDATA",
        "LOCALAPPDATA",
        "DOTNET_CLI_HOME",
        "NUGET_PACKAGES",
        "NUGET_HTTP_CACHE_PATH",
        "NUGET_PLUGINS_CACHE_PATH",
    ):
        assert Path(env[name]).resolve().is_relative_to(root), name
        assert not str(env[name]).startswith(str(operator)), name


def test_child_environment_keeps_only_the_sdk_location_a_restore_requires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = environment_for(tmp_path, monkeypatch)
    # Exactly the one machine location measured to be load-bearing for a Windows restore.
    assert observer.SDK_VARIABLES == ("ProgramW6432",)
    assert env["ProgramW6432"] == str(tmp_path / "operator" / "ProgramW6432")
    # None of the other operator location variables leak in.
    for name in ("ProgramFiles", "ProgramData", "ALLUSERSPROFILE", "PUBLIC"):
        assert name not in env


def test_child_environment_creates_the_private_directories_it_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = environment_for(tmp_path, monkeypatch)
    for name in ("APPDATA", "LOCALAPPDATA", "NUGET_PACKAGES", "NUGET_HTTP_CACHE_PATH"):
        assert Path(env[name]).is_dir(), name


def test_child_environment_never_forwards_a_credential_or_a_nuget_feed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("GITHUB_TOKEN", "NUGET_API_KEY", "VSS_NUGET_EXTERNAL_FEED_ENDPOINTS"):
        monkeypatch.setenv(name, "must-not-leak")
    env = environment_for(tmp_path, monkeypatch)
    for name in ("GITHUB_TOKEN", "NUGET_API_KEY", "VSS_NUGET_EXTERNAL_FEED_ENDPOINTS"):
        assert name not in env


def test_child_environment_disables_shared_build_servers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = environment_for(tmp_path, monkeypatch)
    assert env["DOTNET_CLI_DO_NOT_USE_MSBUILD_SERVER"] == "1"
    assert env["MSBUILDDISABLENODEREUSE"] == "1"
    assert env["UseSharedCompilation"] == "false"


def test_peer_exits_and_retains_stderr_even_when_it_exceeds_the_pipe(tmp_path):
    log = tmp_path / "peer.stderr"
    size = 16 * 1024 * 1024
    marker = "complete"
    writer = f"import sys; sys.stderr.buffer.write(b'x' * {size} + b'{marker}'); sys.stderr.flush()"
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT") if key in os.environ}

    async def run_writer():
        with log.open("xb") as stderr:
            peer = await observer.spawn(Path(sys.executable), ["-c", writer], tmp_path, env, stderr=stderr)
        try:
            assert await asyncio.wait_for(peer.wait(), 5) == 0
        finally:
            if peer.returncode is None:
                peer.kill()
                await asyncio.wait_for(peer.communicate(), 5)

    asyncio.run(run_writer())
    assert log.stat().st_size == size + len(marker)
    assert observer.read_diagnostics(log) == "x" * (4000 - len(marker)) + marker


# ------------------------------------------------------------------ preparing


def namespace(tmp_path: Path, **overrides: object) -> argparse.Namespace:
    entry = tmp_path / "peer"
    entry.write_text("", encoding="utf-8")
    debugger = tmp_path / "netcoredbg"
    debugger.write_text("", encoding="utf-8")
    program = tmp_path / "NativePauseApp.dll"
    program.write_bytes(b"assembly")
    root = tmp_path / "root"
    root.mkdir()
    output = tmp_path / "output"
    output.mkdir()
    values: dict[str, object] = {
        "peer": "native",
        "platform": "linux-x64",
        "entry": entry,
        "debugger": debugger,
        "program": program,
        "sha": "cafe",
        "journey": "full",
        "root": root,
        "output": output,
        "peer_arguments": ["--legacy-compat"],
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def test_prepare_refuses_before_any_subprocess_on_a_workstation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    with pytest.raises(ValueError, match="disposable GitHub-hosted runner"):
        observer.prepare(namespace(tmp_path))


def test_prepare_requires_the_native_implicit_route(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    hosted(monkeypatch)
    with pytest.raises(ValueError, match="legacy-compat"):
        observer.prepare(namespace(tmp_path, peer_arguments=[]))


def test_prepare_refuses_a_reused_project_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    hosted(monkeypatch)
    arguments = namespace(tmp_path)
    (arguments.root / "leftover.txt").write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="must be fresh"):
        observer.prepare(arguments)


def test_prepare_refuses_a_reused_output_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    hosted(monkeypatch)
    arguments = namespace(tmp_path)
    (arguments.output / "observation.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="must be fresh"):
        observer.prepare(arguments)


@pytest.mark.parametrize(
    "extra",
    [
        ["--legacy-compat", "--project", "/somewhere"],
        ["--legacy-compat", "--project-from-cwd"],
    ],
)
def test_prepare_refuses_a_caller_supplied_project_pin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, extra: list[str]
) -> None:
    hosted(monkeypatch)
    with pytest.raises(ValueError, match="pins --project itself"):
        observer.prepare(namespace(tmp_path, peer_arguments=extra))


def test_prepare_accepts_the_python_peers_bare_route(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    hosted(monkeypatch)
    inputs = observer.prepare(namespace(tmp_path, peer="python", peer_arguments=[]))
    assert inputs.arguments == []
    assert inputs.program.name == "NativePauseApp.dll"


# ------------------------------------------------- inherited identity bounds


def test_same_program_rejects_any_other_extension(tmp_path: Path) -> None:
    assembly = tmp_path / "NativePauseApp.dll"
    assert observer.same_program(assembly, tmp_path / "NativePauseApp.exe")
    assert not observer.same_program(assembly, tmp_path / "NativePauseApp.pdb")
    assert not observer.same_program(assembly, tmp_path / "NativePauseApp.runtimeconfig.json")
    assert not observer.same_program(assembly, tmp_path / "NativePauseApp.dll.bak")
    assert not observer.same_program(assembly, tmp_path / "Other.dll")


class FakeProcess:
    """A psutil stand-in: pid, creation time, parent, children and process metadata."""

    def __init__(
        self,
        table: FakeTable,
        pid: int,
        birth: float,
        parent: int,
        exe: str = "",
        arguments: list[str] | None = None,
        working: str | None = None,
    ) -> None:
        self.table = table
        self.pid = pid
        self.birth = birth
        self.parent = parent
        self.exe_name = exe
        self.argv = list(arguments or [])
        self.working = working
        self.alive = True

    def create_time(self) -> float:
        return self.birth

    def status(self) -> str:
        return observer.psutil.STATUS_ZOMBIE if not self.alive else observer.psutil.STATUS_RUNNING

    def is_running(self) -> bool:
        return self.alive

    def ppid(self) -> int:
        return self.parent

    def exe(self) -> str:
        if not self.alive:
            raise observer.psutil.NoSuchProcess(self.pid)
        return self.exe_name

    def cmdline(self) -> list[str]:
        if not self.alive:
            raise observer.psutil.NoSuchProcess(self.pid)
        return list(self.argv)

    def cwd(self) -> str:
        if self.working is None:
            raise observer.psutil.AccessDenied(self.pid)
        return self.working

    def children(self) -> list[FakeProcess]:
        return [row for row in self.table.rows.values() if row.parent == self.pid and row.alive]


class FakeTable:
    def __init__(self) -> None:
        self.rows: dict[int, FakeProcess] = {}

    def add(self, process: FakeProcess) -> FakeProcess:
        self.rows[process.pid] = process
        return process

    def lookup(self, pid: int) -> FakeProcess:
        row = self.rows.get(pid)
        if row is None or not row.alive:
            raise observer.psutil.NoSuchProcess(pid)
        return row


def build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[FakeTable, Any]:
    """Observer PID 1, spawned peer 10, adapter 20, fixture 30, foreign sibling 90."""
    table = FakeTable()
    table.add(FakeProcess(table, 1, 1.0, 0, exe=str(tmp_path / "python")))
    table.add(FakeProcess(table, 10, 10.0, 1, exe=str(tmp_path / "peer")))
    table.add(FakeProcess(table, 20, 20.0, 10, exe=str(tmp_path / "netcoredbg")))
    fixture = tmp_path / "project" / "NativePauseApp.dll"
    table.add(
        FakeProcess(
            table,
            30,
            30.0,
            20,
            exe=str(tmp_path / "dotnet"),
            arguments=["dotnet", str(fixture), *observer.ARGUMENTS],
        )
    )
    table.add(FakeProcess(table, 90, 90.0, 1, exe=str(tmp_path / "unrelated")))
    monkeypatch.setattr(observer.psutil, "Process", table.lookup)
    monkeypatch.setattr(observer.os, "getpid", lambda: 1)
    owned = observer.Owned.anchor_at(10, tmp_path / "peer", tmp_path / "netcoredbg", fixture)
    return table, owned


def test_anchor_records_the_spawned_peer_role_and_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, owned = build(tmp_path, monkeypatch)
    assert owned.anchor == (10, 10.0)
    assert owned.known[owned.anchor]["role"] == "peer"
    assert owned.known[owned.anchor]["parent"] == (1, 1.0)


def test_anchor_refuses_a_peer_that_is_not_this_observers_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    table = FakeTable()
    table.add(FakeProcess(table, 1, 1.0, 0, exe=str(tmp_path / "python")))
    table.add(FakeProcess(table, 10, 10.0, 77, exe=str(tmp_path / "peer")))
    monkeypatch.setattr(observer.psutil, "Process", table.lookup)
    with pytest.raises(ValueError, match="not this observer"):
        observer.Owned.anchor_at(
            10, tmp_path / "peer", tmp_path / "netcoredbg", tmp_path / "p.dll"
        )


def test_sample_admits_only_the_anchors_descendants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, owned = build(tmp_path, monkeypatch)
    roles = {row["pid"]: row["role"] for row in owned.sample()}
    assert roles == {20: "adapter", 30: "fixture"}
    assert (90, 90.0) not in owned.known


def test_fixture_exec_keeps_the_admitted_lifetime_and_parent(tmp_path, monkeypatch):
    table, owned = build(tmp_path, monkeypatch)
    fixture = table.rows[30]
    image, argv = fixture.exe_name, fixture.argv
    fixture.exe_name, fixture.argv = table.rows[20].exe_name, []
    owned.sample()
    assert owned.admit_bound(30) is None

    fixture.exe_name, fixture.argv = image, argv
    row = owned.admit_bound(30)
    assert row is not None and row["role"] == "fixture" and row["image"] == image
    assert row["birth"] == fixture.birth and row["parent"] == (20, 20.0)
    assert owned.live_fixtures() == [row]
    fixture.parent = 90
    assert owned.admit_bound(30) is None


def test_sample_rejects_a_descendant_whose_parent_link_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    table, owned = build(tmp_path, monkeypatch)
    owned.sample()
    table.rows[30].parent = 90
    assert not owned.ancestry((30, 30.0))
    assert owned.sample() == []


def test_recycled_pids_keep_the_old_adapter_and_fixture_witnesses(tmp_path, monkeypatch):
    table, owned = build(tmp_path, monkeypatch)
    assert len(owned.sample()) == 2
    for pid in (20, 30):
        old = table.rows[pid]
        table.add(FakeProcess(table, pid, old.birth + 10, old.parent,
                              exe=old.exe_name, arguments=old.argv))
    assert len(owned.sample()) == 2
    assert sorted((row["pid"], row["birth"]) for row in owned.known.values()) == [
        (10, 10.0), (20, 20.0), (20, 30.0), (30, 30.0), (30, 40.0),
    ]
    assert owned.current(30)["parent"] == (20, 30.0)
    assert not owned.ancestry((30, 30.0))
    assert owned.ancestry((30, 40.0))


def test_ancestry_stops_at_the_anchor_and_rejects_a_detached_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    table, owned = build(tmp_path, monkeypatch)
    owned.sample()
    assert owned.ancestry((30, 30.0))
    table.rows[20].alive = False
    assert not owned.ancestry((30, 30.0))


def test_retain_refuses_a_process_with_the_same_name_but_no_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, owned = build(tmp_path, monkeypatch)
    owned.sample()
    forged = {
        "generation": "g",
        "pid": 90,
        "startedUnixMs": 90_000,
        "cwd": str(tmp_path),
        "argv": ["dotnet", "NativePauseApp.dll", *observer.ARGUMENTS],
        "env": {name: "v" for name in observer.FACT_ENVIRONMENT},
    }
    with pytest.raises(ValueError, match="not an independently live descendant"):
        owned.retain(forged, "g")


def test_retain_binds_one_generation_to_one_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, owned = build(tmp_path, monkeypatch)
    owned.sample()
    facts = {
        "generation": "g1",
        "pid": 30,
        "startedUnixMs": 30_000,
        "cwd": str(tmp_path),
        "argv": ["dotnet", "NativePauseApp.dll", *observer.ARGUMENTS],
        "env": {name: "v" for name in observer.FACT_ENVIRONMENT},
    }
    assert owned.retain(facts, "g1")["pid"] == 30
    with pytest.raises(ValueError, match="reuses an already retained"):
        owned.retain({**facts, "generation": "g2"}, "g2")


def test_retain_rejects_a_start_time_from_another_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, owned = build(tmp_path, monkeypatch)
    owned.sample()
    facts = {
        "generation": "g1",
        "pid": 30,
        "startedUnixMs": 1_000,
        "cwd": str(tmp_path),
        "argv": ["dotnet", "NativePauseApp.dll", *observer.ARGUMENTS],
        "env": {name: "v" for name in observer.FACT_ENVIRONMENT},
    }
    with pytest.raises(ValueError, match="start time"):
        owned.retain(facts, "g1")


def test_relative_assembly_only_counts_from_its_own_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    table = FakeTable()
    table.add(FakeProcess(table, 1, 1.0, 0, exe=str(tmp_path / "python")))
    table.add(FakeProcess(table, 10, 10.0, 1, exe=str(tmp_path / "peer")))
    program = tmp_path / "project" / "NativePauseApp.dll"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    table.add(
        FakeProcess(
            table,
            20,
            20.0,
            10,
            exe=str(tmp_path / "dotnet"),
            arguments=["dotnet", "NativePauseApp.dll"],
            working=str(elsewhere),
        )
    )
    monkeypatch.setattr(observer.psutil, "Process", table.lookup)
    monkeypatch.setattr(observer.os, "getpid", lambda: 1)
    owned = observer.Owned.anchor_at(10, tmp_path / "peer", tmp_path / "netcoredbg", program)
    roles = {row["pid"]: row["role"] for row in owned.sample()}
    assert roles == {20: "descendant"}


class StubPeer:
    def __init__(self, states: list[str | None]) -> None:
        self.states = states
        self.index = 0

    async def call(
        self, name: str, arguments: dict[str, Any], timeout: float | None = None
    ) -> tuple[bool, dict[str, Any]]:
        state = self.states[min(self.index, len(self.states) - 1)]
        self.index += 1
        return False, ({} if state is None else {"state": state})


@pytest.mark.parametrize("state", [None, "unknown", "idle", "terminated"])
def test_live_state_requires_an_explicit_running_state(state: str | None) -> None:
    with pytest.raises(ValueError):
        asyncio.run(observer.await_running(StubPeer([state]), "g1", timeout=0.05))


def test_live_state_accepts_an_explicit_running_state() -> None:
    peer = StubPeer(["unknown", "running"])
    assert asyncio.run(observer.await_running(peer, "g1", timeout=0.5)) == "running"


def startup_build_failure(project_file):
    return {
        "available": True, "state": "failed", "success": False, "command": "build",
        "projectPath": str(project_file), "exitCode": 1, "stdout": observer.STARTUP_FAILURE_MARKER,
    }


@pytest.mark.parametrize(
    ("reply", "change", "remaining", "message"),
    [
        ((False, {"success": True}), {}, [], "refused"),
        ((True, {"error": "build failed"}), {"stdout": "unrelated build error"}, [], "injected"),
        ((True, {"error": "build failed"}), {"command": "restore"}, [], "injected"),
        ((True, {"error": "build failed"}), {}, [{"pid": 51}], "survived"),
    ],
)
def test_failed_startup_requires_its_own_build_failure_and_no_survivor(
    tmp_path, reply, change, remaining, message,
):
    project_file = tmp_path / observer.PROJECT_FILE
    report = startup_build_failure(project_file)
    with pytest.raises(ValueError, match=message):
        observer.require_failed_startup(reply, {**report, **change}, project_file, remaining)


def test_build_failure_control_accepts_a_matching_failed_compilation(tmp_path):
    project_file = tmp_path / observer.PROJECT_FILE
    observer.require_failed_startup(
        (True, {"error": "START_DEBUG_BUILD_FAILED"}), startup_build_failure(project_file), project_file, [],
    )


def test_entry_continuity_rejects_same_pid_with_a_different_os_birth():
    with pytest.raises(ValueError, match="entry-stopped lifetime"):
        observer.require_entry_identity({"pid": 51, "birth": 100.0}, {"pid": 51, "birth": 101.0})


# ------------------------------------------------------------ restart contract


def build_body(**data: Any) -> dict[str, Any]:
    return {"state": "running", "message": "Build: 0 errors, 0 warnings", "data": data}


def test_build_report_reads_the_python_peers_success(tmp_path: Path) -> None:
    project = tmp_path / "NativePauseApp.csproj"
    report = observer.build_report(
        build_body(
            success=True,
            state="ready",
            command="build",
            projectPath=str(project),
            configuration="Debug",
            errorCount=0,
            warningCount=0,
            durationMs=812.5,
            exitCode=0,
        )
    )
    assert report["available"] is True
    assert report["success"] is True
    assert report["command"] == "build"
    assert report["configuration"] == "Debug"
    assert report["exitCode"] == 0
    assert report["durationMs"] == 812.5
    assert observer.names_project(report, project)


def test_build_report_reads_the_native_hosts_success(tmp_path: Path) -> None:
    project = tmp_path / "NativePauseApp.csproj"
    report = observer.build_report(
        build_body(
            success=True,
            state="ready",
            command="build",
            projectPath=str(project),
            configuration="Debug",
            durationMs=1904.0,
            exitCode=0,
            errorCount=0,
            warningCount=0,
        )
    )
    assert report["available"] is True
    assert observer.names_project(report, project)


def test_build_report_of_no_build_is_an_explicit_gap_not_a_success() -> None:
    report = observer.build_report(
        {"state": "running", "data": {"message": "No build has been performed yet."}}
    )
    assert report == {"available": False, "message": "No build has been performed yet."}
    assert report.get("success") is not True


def test_build_report_refuses_to_name_another_project(tmp_path: Path) -> None:
    report = observer.build_report(
        build_body(success=True, projectPath=str(tmp_path / "Other.csproj"))
    )
    assert not observer.names_project(report, tmp_path / "NativePauseApp.csproj")


def test_build_report_keeps_the_failure_s_own_output_verbatim(tmp_path: Path) -> None:
    """The recorded cause is the peer's captured output, not a paraphrase of its kind."""
    report = observer.build_report(
        build_body(
            success=False,
            state="failed",
            command="restore",
            projectPath=str(tmp_path / "NativePauseApp.csproj"),
            configuration="Debug",
            durationMs=120.5,
            exitCode=1,
            errorCount=1,
            warningCount=0,
            stdout="error : Value cannot be null. (Parameter 'path1')\n",
            stderr="the SDK sent output here\n",
            commandLine=["dotnet", "restore", "NativePauseApp.csproj"],
            workingDirectory=str(tmp_path),
        )
    )
    assert report["success"] is False
    assert report["state"] == "failed"
    assert report["command"] == "restore"
    assert report["stdout"] == "error : Value cannot be null. (Parameter 'path1')\n"
    assert report["stderr"] == "the SDK sent output here\n"
    assert report["commandLine"] == ["dotnet", "restore", "NativePauseApp.csproj"]
    assert report["workingDirectory"] == str(tmp_path)
    assert report["exitCode"] == 1


def test_restart_of_a_different_project_cannot_count_as_this_build(tmp_path: Path) -> None:
    report = observer.build_report(
        build_body(success=True, projectPath=str(tmp_path / "NativePauseApp.csproj"))
    )
    assert observer.names_project(report, tmp_path / "NativePauseApp.csproj")
    assert not observer.names_project(report, tmp_path / "other" / "NativePauseApp.csproj")


@pytest.mark.parametrize("tool", ["start_debug", "restart_debug"])
def test_peer_rejects_generation_leaked_outside_the_launch_payload(monkeypatch, tool):
    generation = "owned-launch-generation-42"
    peer = observer.Peer(SimpleNamespace(stdout=object(), stdin=object()), [])
    args = {"env": {observer.GENERATION_VARIABLE: generation}} if tool == "start_debug" else {"rebuild": False}

    async def begin(name, arguments):
        return 4

    async def await_response(request, timeout):
        return {"result": {"structuredContent": {"state": "running"}, "_meta": {"retained": generation}}}

    monkeypatch.setattr(peer, "begin_tool", begin)
    monkeypatch.setattr(peer, "await_response", await_response)
    kwargs = {"launch_generation": generation} if tool == "restart_debug" else {}
    with pytest.raises(ValueError, match="raw launch reply exposed") as failure:
        asyncio.run(peer.call(tool, args, **kwargs))
    assert generation not in str(failure.value)


def test_restart_request_names_only_the_rebuild_flag() -> None:
    assert observer.restart_request(False) == {"rebuild": False}
    assert observer.restart_request(True) == {"rebuild": True}


class FactsPeer:
    def __init__(self, text: str, *snapshots: str) -> None:
        self.text = text
        self.snapshots = iter(snapshots)

    async def call(
        self, name: str, arguments: dict[str, Any], timeout: float | None = None
    ) -> tuple[bool, dict[str, Any]]:
        text = self.text
        self.text = next(self.snapshots, text)
        return False, {"state": "running", "data": {"output": text}}


def test_await_facts_waits_for_terminated_line_after_partial_dap_chunk() -> None:
    report = facts(argv=["dotnet", "NativePauseApp.dll", "x" * 270])
    raw = line(report)
    partial = "NATIVE_PAUSE_READY\r\n" + raw[:256]
    whole = "NATIVE_PAUSE_READY\r\n" + raw + "\r\n"
    assert asyncio.run(observer.await_facts(FactsPeer(partial, whole), "gen-1")) == (report, whole)


def test_restart_facts_exclude_the_replaced_lifetime() -> None:
    # A restart replays the saved environment, so both lifetimes share one generation.
    text = "\n".join(
        [
            line(facts(pid=4242, startedUnixMs=1_700_000_000_000)),
            line(facts(pid=5252, startedUnixMs=1_700_000_060_000)),
            "",
        ]
    )
    found, _ = asyncio.run(
        observer.await_facts(
            FactsPeer(text),
            "gen-1",
            timeout=1.0,
            replaced=(4242, 1_700_000_000_000),
        )
    )
    assert (found["pid"], found["startedUnixMs"]) == (5252, 1_700_000_060_000)
    assert found["generation"] == "gen-1"


def test_restart_facts_accept_a_recycled_pid_from_a_new_lifetime() -> None:
    text = "\n".join(
        [
            line(facts(pid=4242, startedUnixMs=1_700_000_000_000)),
            line(facts(pid=4242, startedUnixMs=1_700_000_060_000)),
            "",
        ]
    )
    found, _ = asyncio.run(
        observer.await_facts(
            FactsPeer(text),
            "gen-1",
            timeout=1.0,
            replaced=(4242, 1_700_000_000_000),
        )
    )
    assert found["startedUnixMs"] == 1_700_000_060_000


def test_restart_facts_wait_for_a_second_lifetime_instead_of_reusing_the_first() -> None:
    text = line(facts(pid=4242, startedUnixMs=1_700_000_000_000)) + "\n"
    with pytest.raises(ValueError, match="never reported its facts"):
        asyncio.run(
            observer.await_facts(
                FactsPeer(text),
                "gen-1",
                timeout=0.05,
                replaced=(4242, 1_700_000_000_000),
            )
        )


def test_fresh_launch_still_requires_exactly_one_facts_line() -> None:
    text = "\n".join([line(facts(pid=4242)), line(facts(pid=5252)), ""])
    with pytest.raises(ValueError, match="reported 2 facts lines"):
        asyncio.run(observer.await_facts(FactsPeer(text), "gen-1", timeout=1.0))


def test_facts_line_returns_the_wire_bytes_of_that_lifetime() -> None:
    older = facts(pid=4242, startedUnixMs=1_700_000_000_000)
    newer = facts(pid=5252, startedUnixMs=1_700_000_060_000)
    text = "\n".join(["NATIVE_PAUSE_READY", line(older), line(newer), ""])
    assert observer.facts_line(text, newer) == line(newer)
    assert observer.facts_line(text, older) == line(older)


def test_facts_line_refuses_a_lifetime_the_wire_never_carried() -> None:
    with pytest.raises(ValueError, match="No facts line on the wire"):
        observer.facts_line(
            line(facts(pid=4242)), facts(pid=4242, startedUnixMs=1_700_000_999_000)
        )


class RefusingPeer:
    """Answers restart_debug with a refusal and get_build_diagnostics with a failure."""

    def __init__(self, refusal: str, diagnostics: dict[str, Any] | None) -> None:
        self.refusal = refusal
        self.diagnostics = diagnostics
        self.calls: list[str] = []

    async def call(
        self, name: str, arguments: dict[str, Any], timeout: float | None = None, *,
        launch_generation: str | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        self.calls.append(name)
        if name == "restart_debug":
            assert launch_generation is not None
            return False, {"error": self.refusal, "state": "idle"}
        if name == "get_build_diagnostics":
            return False, self.diagnostics or {}
        raise AssertionError(f"unexpected call {name}")


def stage_artifact(tmp_path: Path) -> Path:
    assembly = tmp_path / "NativePauseApp.dll"
    assembly.write_bytes(b"assembly")
    return assembly


def test_a_refused_restart_records_both_parts_of_the_cause(tmp_path: Path) -> None:
    assembly = stage_artifact(tmp_path)
    peer = RefusingPeer(
        "Restore failed: 0 errors",
        {
            "state": "idle",
            "message": "Build: 1 errors, 0 warnings",
            "data": {
                "success": False,
                "state": "failed",
                "command": "restore",
                "projectPath": str(tmp_path / "NativePauseApp.csproj"),
                "configuration": "Debug",
                "exitCode": 1,
                "stdout": "error : Value cannot be null. (Parameter 'path1')\n",
            },
        },
    )
    stages: dict[str, Any] = {"launches": [], "restarts": [], "refusals": [], "stops": []}
    previous = {
        "label": "g2",
        "generation": "g2",
        "pid": 4242,
        "birth": 4242.0,
        "startedUnixMs": 1_700_000_000_000,
        "program": str(assembly),
        "cwd": str(tmp_path),
        "argv": ["dotnet", "NativePauseApp.dll", *observer.ARGUMENTS],
        "environment": {name: "v" for name in observer.FACT_ENVIRONMENT},
    }
    with pytest.raises(ValueError, match="was refused: Restore failed: 0 errors"):
        asyncio.run(
            observer.restart_and_observe(
                peer,
                _no_owner(),
                previous,
                tmp_path / "NativePauseApp.csproj",
                rebuild=True,
                label="g2-built",
                stages=stages,
            )
        )
    recorded = stages["refusals"][0]
    assert recorded["refusal"] == "Restore failed: 0 errors"
    assert recorded["rebuild"] is True
    assert recorded["build"]["success"] is False
    assert recorded["build"]["stdout"].startswith("error : Value cannot be null")
    assert peer.calls == ["get_build_diagnostics", "restart_debug", "get_build_diagnostics"]


def _no_owner() -> Any:
    """A stand-in for Owned: a refusal happens before any descendant is sampled."""
    return object()


@pytest.mark.parametrize("damage", [
    None, "wrong-owner", "force-as-int", "mismatched-id", "duplicate", "reordered", "rpc-error",
])
def test_mux_refusal_is_bound_to_the_original_mcp_exchange(damage):
    body = {"error": "Debug session is owned by another agent.", "state": "running"}
    request = {"direction": "sent", "jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {
        "name": "cleanup_processes", "arguments": {"force": True},
        "_meta": {"muxSessionId": "agent-B"},
    }}
    reply = {"direction": "received", "jsonrpc": "2.0", "id": 12,
             "result": {"structuredContent": body}}
    frames = [request, reply]
    if damage == "wrong-owner":
        request["params"]["_meta"]["muxSessionId"] = "agent-A"
    elif damage == "force-as-int":
        request["params"]["arguments"]["force"] = 1
    elif damage == "mismatched-id":
        reply["id"] = 13
    elif damage == "duplicate":
        frames.append(reply.copy())
    elif damage == "reordered":
        frames.reverse()
    elif damage == "rpc-error":
        reply["error"] = {"code": -32602, "message": body["error"]}
        del reply["result"]

    def read_reply():
        return observer.mux_reply(frames, 12, "cleanup_processes", {"force": True}, "agent-B")

    if damage:
        with pytest.raises(ValueError, match="cleanup_processes request 12"):
            read_reply()
    else:
        assert read_reply() == (False, body)


ACTIVE_SESSION = "A debug session is already active; stop it before starting another."


@pytest.mark.parametrize(("tool", "error", "allowed"), [
    ("attach_debug", ACTIVE_SESSION, True),
    ("terminate_debug", ACTIVE_SESSION, False),
    ("cleanup_processes", "Debug session is owned by another agent (session agent-A). ", True),
    ("cleanup_processes", "Debug session is owned by another agent (session agent-B). ", False),
    ("attach_debug", "Unsupported or invalid argument.", False),
    ("terminate_debug", None, False),
])
def test_mux_distinguishes_refusal_reasons_from_rpc_validation_and_success(tool, error, allowed):
    body = {"error": error} if error else {"success": True}
    if allowed:
        assert observer.require_mux_refusal(tool, body, "agent-A") == error
    else:
        with pytest.raises(ValueError, match="did not return a session refusal"):
            observer.require_mux_refusal(tool, body, "agent-A")


@pytest.mark.parametrize(("change", "error"), [
    (None, None),
    ("reuse", "did not survive B's attach_debug"),
    ("foreign-success", "terminate_debug did not return a session refusal"),
    ("conflicting-refusal", "terminate_debug did not return a session refusal"),
    ("wrong-running-pid", "A did not see its original fixture running"),
    ("stop-without-exit", "survived A's stop_debug"),
])
def test_mux_checks_each_effect_on_the_owned_lifetime(monkeypatch, tmp_path, change, error):
    from types import SimpleNamespace

    pid, birth = 47, 1_700_000_000.345
    target = {"pid": pid, "birth": birth}
    current_birth = birth
    frames = []
    stages = {"launches": []}
    launches = {}

    async def facts(_peer, _generation):
        return target, "fixture output is tested separately"

    async def retain(_peer, owned, _program, _cwd, generation, _collected, _body):
        owned.generations[generation] = pid, birth
        return target

    def read_live(seen_pid, seen_birth):
        if (seen_pid, seen_birth) == (pid, current_birth):
            return SimpleNamespace(pid=pid, create_time=lambda: current_birth)
        return None

    async def gone(generation):
        return read_live(*launches[generation]) is None

    monkeypatch.setattr(observer, "await_facts", facts)
    monkeypatch.setattr(observer, "finish_launch", retain)
    monkeypatch.setattr(observer, "live", read_live)

    async def run():
        reader = asyncio.StreamReader()

        def write(line):
            nonlocal current_birth
            request = json.loads(line)
            tool = request["params"]["name"]
            if tool == "start_debug":
                body = {"state": "running"}
            elif tool == "get_debug_state":
                body = {"state": "running", "debuggeePid": pid + (change == "wrong-running-pid")}
            elif tool == "stop_debug":
                if change != "stop-without-exit":
                    current_birth = None
                body = {"state": "idle", "success": True}
            elif tool == "terminate_debug" and change in ("foreign-success", "conflicting-refusal"):
                body = {"success": True}
                if change == "conflicting-refusal":
                    body["error"] = "Debug session is owned by another agent."
            else:
                body = {"error": "Debug session is owned by another agent.", "state": "running"}
                if tool == "attach_debug" and change == "reuse":
                    current_birth = birth + 0.001
            reply = {"jsonrpc": "2.0", "id": request["id"], "result": {"structuredContent": body}}
            reader.feed_data(json.dumps(reply).encode() + b"\n")

        async def drain():
            return None

        process = SimpleNamespace(stdin=SimpleNamespace(write=write, drain=drain), stdout=reader)
        peer = observer.Peer(process, frames, mux_session="agent-A")
        owned = SimpleNamespace(sample=list, generations=launches, gone=gone)
        await observer.observe_mux(peer, owned, tmp_path / "NativePauseApp.dll", tmp_path, stages)

    if error:
        with pytest.raises(ValueError, match=error):
            asyncio.run(run())
        assert not stages["mux"]["ownerStop"].get("exitedIdentity")
    else:
        asyncio.run(run())
        sent = [frame["params"] for frame in frames if frame["direction"] == "sent"]
        assert [(params["name"], params["_meta"]["muxSessionId"]) for params in sent] == [
            ("start_debug", "agent-A"), ("attach_debug", "agent-B"), ("terminate_debug", "agent-B"),
            ("cleanup_processes", "agent-B"), ("get_debug_state", "agent-A"),
            ("stop_debug", "agent-A"),
        ]
        assert sent[1]["arguments"] == {"process_id": pid}
        assert sent[3]["arguments"] == {"force": True}
        assert [attempt["after"] for attempt in stages["mux"]["attempts"]] == [target] * 3
        assert stages["mux"]["ownerStop"]["exitedIdentity"] == target


@pytest.mark.parametrize("journey_failed", [False, True])
def test_observe_preserves_raw_evidence_when_escalated_wait_times_out(tmp_path, monkeypatch, journey_failed):
    from types import SimpleNamespace

    source = built(tmp_path)
    root, output = tmp_path / "run", tmp_path / "evidence"
    root.mkdir()
    output.mkdir()
    killed = []
    frame = {"direction": "received", "id": 3, "result": {}}

    async def wait():
        raise asyncio.TimeoutError("original peer did not exit")

    async def spawn(*args, stderr):
        return SimpleNamespace(pid=7, wait=wait, kill=lambda: killed.append(7), stderr=None,
                               stdin=SimpleNamespace(is_closing=lambda: True), stdout=object())

    async def settled():
        return [{"pid": 8, "birth": 20.0, "role": "adapter"}]

    async def journey(inputs, peer, owned, profile, program, project, stages, shim):
        peer.frames.append(frame)
        stages["launches"].append({"pid": 8})
        if journey_failed:
            raise ValueError("original launch failure")
        return {}

    anchor = (7, 10.0)
    owner = SimpleNamespace(anchor=anchor, known={anchor: {"pid": 7, "birth": 10.0}}, settled=settled)
    monkeypatch.setattr(observer.Owned, "anchor_at", lambda *args: owner)
    monkeypatch.setattr(observer, "spawn", spawn)
    monkeypatch.setattr(observer, "journey", journey)
    monkeypatch.setattr(observer, "child_environment", lambda *args: {})
    inputs = observer.Inputs("native", "windows-x64", source, [], source, source, root, output, "sha", "restart")
    exception = ValueError if journey_failed else asyncio.TimeoutError
    primary = "original launch failure" if journey_failed else "original peer did not exit"
    with pytest.raises(exception, match=primary):
        asyncio.run(observer.observe(inputs))
    cleanup = json.loads((output / "cleanup.json").read_bytes())
    observation = json.loads((output / "observation.json").read_bytes())
    assert killed == [7] and cleanup["eof"] is None and cleanup["remaining"] == [{"pid": 8, "birth": 20.0, "role": "adapter"}]
    assert primary in observation["failure"] and not observation["complete"]
    assert cleanup["teardownErrors"] == ["peer EOF: TimeoutError: original peer did not exit"]
    assert observation["stages"]["launches"] == [{"pid": 8}]
    assert json.loads((output / "frames.json").read_bytes()) == [frame]


@pytest.mark.parametrize("read_failed", [False, True])
def test_quiet_does_not_substitute_empty_output_for_missing_eof(read_failed):
    from types import SimpleNamespace

    async def wait():
        return 0

    async def read():
        if read_failed:
            raise asyncio.TimeoutError
        return b""

    peer = SimpleNamespace(stdin=SimpleNamespace(is_closing=lambda: True),
                           stdout=SimpleNamespace(read=read), process=SimpleNamespace(wait=wait))
    assert asyncio.run(observer.quiet(peer))["stdout_eof"] is not read_failed
