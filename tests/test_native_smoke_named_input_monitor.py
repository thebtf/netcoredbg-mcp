"""Data-only controls for distinguishing actual named v1 evidence from nearby routes."""

import asyncio
import json
from contextlib import asynccontextmanager, contextmanager
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from . import native_smoke_named_input_monitor as monitor

CANARY = monitor.Canary(Path("fixture") / "canary" / "value.txt", "original", "new nonce")
PLAN = monitor.plan("case-1", "transition-1", CANARY)
MUTANT = monitor.op_mutation(PLAN)


def exchange(tool, plan, receipt):
    return {"request": {"id": 3, "jsonrpc": "2.0", "method": "tools/call", "params": {
        "name": tool, "arguments": {"plan": deepcopy(plan)},
    }}, "response": {"id": 3, "jsonrpc": "2.0", "result": {"structuredContent": {"data": receipt}}}}


def result(*, blocked=False):
    status = "BLOCKED" if blocked else "PASS"
    before = {"phase": "step", "name": monitor.MONITOR, "status": status, "result": {
        "status": status, "window": "before_action", "basis": "win32_raw_input",
        "monitor": {"registration": "active", "queue_depth": 0, "sequence": 0, "last_input_tick_ms": 12,
                    "events": []},
    }}
    if blocked:
        before["result"].update(basis="monitor_unavailable", reason=monitor.REFUSAL)
        before["result"].pop("monitor")
        rows = [before]
    else:
        restore = {"phase": "step", "name": monitor.RESTORE, "status": "PASS", "result": {
            "status": "PASS", "path": str(CANARY.path), "source": "baseline_text", "char_count": 9, "byte_count": 9,
        }}
        after = deepcopy(before)
        after["result"]["window"] = "after_action"
        rows = [before, restore, after]
    receipt = {"status": status, "reason": monitor.REFUSAL if blocked else "runtime smoke scenario passed",
               "action_count": len(rows), "completed_steps": rows, "failed_assertions": [],
               "cleanup": {"status": "PASS", "failures": []}}
    return {**receipt, "compact": deepcopy(receipt)}


@pytest.mark.parametrize("mode", ["named", "op"])
def test_validate_distinguishes_named_grammar_from_op_dialect(mode):
    mutant = mode == "op"
    sent = MUTANT if mutant else PLAN
    correct = {"status": "INVALID_SETUP" if mutant else "PASS", "can_run": not mutant, "case_count": 0,
               "validation_errors": [f"steps[0].op is not accepted: {monitor.MONITOR}"] if mutant else []}
    monitor.require_validation(exchange(monitor.smoke.VALIDATE, sent, correct), sent, mutant=mutant)
    wrong = {**correct, "validation_errors": ["steps[1].path validation failed: outside project root"]}
    with pytest.raises(ValueError):
        monitor.require_validation(exchange(monitor.smoke.VALIDATE, sent, wrong), sent, mutant=mutant)


def test_exact_op_refusal_does_not_hide_an_unrelated_admission_error():
    wrong = {"status": "INVALID_SETUP", "can_run": False, "validation_errors": [
        f"steps[0].op is not accepted: {monitor.MONITOR}", "steps[1].path validation failed",
    ]}
    with pytest.raises(ValueError, match="different admission refusal"):
        monitor.require_validation(exchange(monitor.smoke.VALIDATE, MUTANT, wrong), MUTANT, mutant=True)


@pytest.mark.parametrize("changed", ["op", "v2", "file", "route", "id"])
def test_named_result_cannot_be_substituted_from_a_different_wire_request(changed):
    wire = exchange(monitor.DIRECT, PLAN, result())
    params = wire["request"]["params"]
    if changed == "op":
        params["arguments"]["plan"] = MUTANT
    elif changed == "v2":
        params["arguments"]["plan"]["schema"] = "netcoredbg.runtime_smoke.v2"
    elif changed == "file":
        params["arguments"] = {"plan_path": "monitor.json"}
    elif changed == "route":
        params["name"] = "runtime_smoke_run_plan"
    else:
        wire["response"]["id"] += 1
    with pytest.raises(ValueError, match="wire request"):
        monitor.require_terminal(wire, PLAN, side="candidate", canary=CANARY)


@pytest.mark.parametrize("changed", ["none", "path", "phase", "tick", "sequence", "registration", "compact"])
def test_positive_receipt_binds_the_action_between_healthy_input_windows(changed):
    receipt = result()
    before, restore, after = receipt["completed_steps"]
    if changed == "path":
        restore["result"]["path"] = str(CANARY.path.with_name("different.txt"))
    elif changed == "phase":
        before["phase"] = "assertion"
    elif changed == "tick":
        after["result"]["monitor"]["last_input_tick_ms"] += 1
    elif changed == "sequence":
        after["result"]["monitor"]["sequence"] += 1
    elif changed == "registration":
        after["result"]["monitor"]["registration"] = "missing"
    elif changed == "compact":
        receipt["compact"]["completed_steps"].reverse()
    wire = exchange(monitor.DIRECT, PLAN, receipt)
    if changed == "none":
        monitor.require_terminal(wire, PLAN, side="candidate", canary=CANARY)
    else:
        with pytest.raises(ValueError):
            monitor.require_terminal(wire, PLAN, side="candidate", canary=CANARY)


def test_wheel_events_can_prove_the_interval_without_claiming_native_registration():
    receipt = result()
    for view in (receipt, receipt["compact"]):
        for row in (view["completed_steps"][0], view["completed_steps"][2]):
            row["result"].update(basis="input_event_stream", monitor={"events": []})
    wire = exchange(monitor.DIRECT, PLAN, receipt)
    monitor.require_terminal(wire, PLAN, side="reference", canary=CANARY)
    with pytest.raises(ValueError, match="clean input windows"):
        monitor.require_terminal(wire, PLAN, side="candidate", canary=CANARY)


@pytest.mark.parametrize("changed", ["none", "no-step", "monitor", "wrong-reason", "extra-step", "transport"])
def test_non_input_refusal_must_reach_the_real_before_step_only(changed):
    receipt = result(blocked=True)
    if changed == "no-step":
        receipt["completed_steps"].clear()
        receipt["action_count"] = 0
    elif changed == "monitor":
        receipt["completed_steps"][0]["result"]["monitor"] = {"events": []}
    elif changed == "wrong-reason":
        receipt["completed_steps"][0]["result"]["reason"] = "input monitor missing baseline"
    elif changed == "extra-step":
        receipt["completed_steps"].append(result()["completed_steps"][1])
        receipt["action_count"] += 1
    wire = exchange(monitor.DIRECT, PLAN, receipt)
    if changed == "transport":
        wire["response"] = {"id": 3, "jsonrpc": "2.0", "error": {"code": -32603, "message": monitor.REFUSAL}}
    if changed == "none":
        monitor.require_terminal(wire, PLAN, side="candidate", canary=CANARY, blocked=True)
    else:
        with pytest.raises(ValueError):
            monitor.require_terminal(wire, PLAN, side="candidate", canary=CANARY, blocked=True)


@pytest.mark.parametrize("change", [{"notified": True}, {"bytesHex": ""}, {"fileId": [1, 3]}, {"lastWriteNs": 2}])
def test_negative_canary_rejects_transient_writes_and_replacement_even_with_original_bytes(change):
    original = {"path": str(CANARY.path), "bytesHex": CANARY.original.encode("ascii").hex(), "notified": False,
                "fileId": [1, 2], "lastWriteNs": 1}
    monitor.require_canary(original, CANARY, restored=False, original=original)
    with pytest.raises(ValueError, match="canary"):
        monitor.require_canary({**original, **change}, CANARY, restored=False, original=original)


@pytest.mark.parametrize("change", [{"createTime": 2.0}, {"threads": {}}, {"threads": {
    "5": {"name": "Default", "receivesInput": True},
}}])
def test_non_input_desktop_observation_must_belong_to_original_peer_and_owned_desktop(change):
    expected = {"name": "ncd044-private", "receivesInput": False}
    identity = {"pid": 1, "create_time": 1.0}
    snapshot = {"pid": 1, "createTime": 1.0, "threads": {"5": expected}}
    monitor.require_desktop(snapshot, identity, expected)
    with pytest.raises(ValueError, match="original installed peer"):
        monitor.require_desktop({**snapshot, **change}, identity, expected)


PRIVATE_DESKTOP = {"name": "ncd044-private", "receivesInput": False}
INSTALL = r"D:\install\native.exe"
PRIVATE_TARGET = r"WinSta0\ncd044-private"
LAUNCH = {"desktop": PRIVATE_TARGET, "inheritedHandles": ["stdin", "stdout", "stderr"],
          "pid": 12, "creationFileTime": 134409352400000001, "image": INSTALL}
LIVE = {"pid": 12, "creationFileTime": 134409352400000001, "image": INSTALL, "live": True}


@pytest.mark.parametrize("change", [
    {"desktop": None}, {"desktop": r"WinSta0\Default"}, {"desktop": r"WinSta0\ncd044-other"},
    {"inheritedHandles": ["stdin", "stdout", "stderr", "desktop"]},
    {"creationFileTime": float(LAUNCH["creationFileTime"])}, {"pid": 14}, {"image": r"D:\other\native.exe"},
])
def test_private_launch_must_pin_target_stdio_and_installed_image(change):
    monitor.require_launch(LAUNCH, 12, Path(INSTALL), PRIVATE_TARGET)
    with pytest.raises(ValueError, match="explicit desktop launch"):
        monitor.require_launch({**LAUNCH, **change}, 12, Path(INSTALL), PRIVATE_TARGET)


@pytest.mark.parametrize("change", [
    {"pid": 13}, {"creationFileTime": LAUNCH["creationFileTime"] + 1}, {"image": r"D:\other\native.exe"},
    {"live": False},
])
def test_named_exchange_must_have_the_original_live_handle_identity(change):
    monitor.require_launch_peer(LIVE, LAUNCH)
    with pytest.raises(ValueError, match="original installed peer"):
        monitor.require_launch_peer({**LIVE, **change}, LAUNCH)


def test_refusal_witness_rejects_a_control_that_did_not_signal():
    seed = {"path": str(CANARY.path), "bytesHex": CANARY.original.encode("ascii").hex(),
            "fileId": [1, 2], "lastWriteNs": 1, "notified": False}
    monitor.require_watch_control({**seed, "notified": True}, seed)
    with pytest.raises(ValueError, match="post-EOF control"):
        monitor.require_watch_control(seed, seed)


@pytest.mark.parametrize("change", ["default-refused", "same-peer", "desktop-still-open"])
def test_refusal_pair_rejects_a_failed_control_or_incomplete_retirement(change):
    private = {"issues": [], "launch": LAUNCH, "privateDesktop": {"closed": True}}
    control = {"issues": [], "launch": {**LAUNCH, "desktop": r"WinSta0\Default", "pid": 23,
                                        "creationFileTime": LAUNCH["creationFileTime"] + 1}}
    private["defaultLauncherControl"] = control
    monitor.require_refusal_pair(private)
    if change == "default-refused":
        control["issues"].append("missing direct v1 accounting or cleanup")
    elif change == "same-peer":
        control["launch"].update(pid=LAUNCH["pid"], creationFileTime=LAUNCH["creationFileTime"])
    else:
        private["privateDesktop"]["closed"] = False
    with pytest.raises(ValueError):
        monitor.require_refusal_pair(private)


@pytest.mark.parametrize("change", [None, "lookalike", "unknown", "foreign-parent", "duplicate-pid", "live", "forced"])
def test_native_cleanup_allows_only_retired_system_console_host(change):
    server = {"pid": 12, "create_time": 2.0, "parent": [3, 1.0], "role": "server",
              "executable": r"D:\install\native.exe"}
    conhost = {"pid": 13, "create_time": 3.0, "parent": [12, 2.0], "role": "descendant",
               "executable": r"C:\Windows\System32\conhost.exe"}
    cleanup = {"observed_total": 2, "observed": [server, conhost], "roles": ["descendant", "server"],
               "remaining": 0, "remaining_identities": [], "forced_terminations": 0, "exitCode": 0,
               "stdoutTail": "", "unowned_suspects": 0,
               "lookalike_scan": {"performed": True, "error": None, "suspects": []}}
    if change == "lookalike":
        conhost["executable"] = r"D:\install\conhost.exe"
    elif change == "unknown":
        conhost["executable"] = None
    elif change == "foreign-parent":
        conhost["parent"][1] = 1.0
    elif change == "duplicate-pid":
        conhost["pid"] = server["pid"]
    elif change == "live":
        cleanup.update(remaining=1, remaining_identities=[[13, 3.0]])
    elif change == "forced":
        cleanup["forced_terminations"] = 1
    assert monitor.cleanup_confirmed(cleanup, server, system_directory=r"C:\Windows\System32") is (change is None)


@pytest.mark.parametrize("moves_after_validation", [False, True])
@pytest.mark.parametrize("substitution", [{"live": False}, {"creationFileTime": 1}])
def test_wrong_or_retired_handle_prevents_named_run(tmp_path, monkeypatch, moves_after_validation, substitution):
    desktop = {"station": "WinSta0", "input": {"name": "Default", "receivesInput": True}}
    calls = []
    executable = tmp_path / "candidate.exe"
    identity = {"pid": 12, "create_time": 2.0, "executable": str(executable), "role": "server",
                "parent": [3, 1.0]}

    @contextmanager
    def watch(path):
        yield lambda timeout=0: {"path": str(path), "bytesHex": path.read_bytes().hex(),
                                 "fileId": [1, 2], "lastWriteNs": path.stat().st_mtime_ns, "notified": False}

    @asynccontextmanager
    async def desktop_peer(*args):
        launch = {**LAUNCH, "image": str(executable)}
        yield SimpleNamespace(pid=12, launch=launch, observe_identity=observe_identity)

    class Peer:
        def __init__(self, *args):
            self.frames, self.exchanges = [], []

        async def initialize(self):
            return {"protocolVersion": monitor.smoke.PROTOCOL}

        async def load_tools(self):
            return [monitor.smoke.VALIDATE, monitor.DIRECT]

        async def call_raw(self, name, arguments):
            calls.append(name)
            assert name == monitor.smoke.VALIDATE
            return exchange(name, arguments["plan"], {
                "status": "PASS", "can_run": True, "case_count": 0, "validation_errors": [],
            })

    async def close(_process, _owned, cleanup):
        cleanup.update({"observed_total": 1, "observed": [identity], "roles": ["server"], "remaining": 0,
                        "remaining_identities": [], "forced_terminations": 0, "exitCode": 0, "stdoutTail": "",
                        "unowned_suspects": 0, "lookalike_scan": {"performed": True, "error": None, "suspects": []}})

    samples = iter([{}, *([{}] if moves_after_validation else []), substitution])

    def observe_identity():
        return {**LIVE, "image": str(executable), **next(samples)}

    windows = SimpleNamespace(watch_canary=watch, input_state=lambda: desktop, start_desktop_peer=desktop_peer,
                              system_directory=lambda: r"C:\Windows\System32")
    monkeypatch.setattr(monitor.pair, "environment", lambda *args: {})
    monkeypatch.setattr(monitor.pair, "require_no_python", lambda env: [])
    monkeypatch.setattr(monitor.smoke, "Owned", lambda *args: SimpleNamespace(
        bind=lambda pid: None, capture=lambda: None, rows={(12, 2.0): identity}))
    monkeypatch.setattr(monitor.smoke, "Peer", Peer)
    monkeypatch.setattr(monitor.smoke, "close_peer", close)
    row = asyncio.run(monitor.observe("candidate", executable, tmp_path / "adapter.exe", tmp_path / "workspace",
                                       tmp_path / "evidence", windows, desktop,
                                       private=monitor.PrivateDesktop(PRIVATE_DESKTOP, {}, lambda: PRIVATE_DESKTOP)))
    assert calls == ([monitor.smoke.VALIDATE] if moves_after_validation else [])
    assert row["canary"]["eof"] == row["canary"]["seed"]
    (issue,) = row["issues"]
    assert "original installed peer" in issue
    assert json.loads((tmp_path / "evidence" / "observations.json").read_bytes()) == row


@pytest.mark.parametrize("failure", [None, "close", "contrast"])
def test_refusal_pair_saves_one_receipt_and_keeps_partial_capture(tmp_path, monkeypatch, failure):
    default = {"name": "Default", "receivesInput": True}
    desktop = {"station": "WinSta0", "input": default, "observer": default}
    archive = tmp_path / "evidence"
    private_out = archive / "candidate-non-input"
    observe_private = monitor.observe
    contrast = {"issues": [], "launch": {**LAUNCH, "desktop": r"WinSta0\Default", "pid": 23}}

    @contextmanager
    def private_desktop(evidence):
        evidence["created"] = PRIVATE_DESKTOP
        try:
            yield monitor.PrivateDesktop(PRIVATE_DESKTOP, evidence, lambda: PRIVATE_DESKTOP)
        finally:
            evidence["closed"] = failure != "close"
            if failure == "close":
                evidence["closeWinError"] = 170

    def no_peer(*args):
        raise OSError("peer setup failed")

    async def observe(*args, default_launcher=False, **kwargs):
        if not default_launcher:
            return await observe_private(*args, **kwargs)
        if failure == "contrast":
            raise OSError("contrast setup failed")
        return contrast

    monkeypatch.setattr(monitor, "os", SimpleNamespace(name="nt", environ={
        "GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted",
    }))
    monkeypatch.setattr(monitor, "WindowsWitness", lambda: SimpleNamespace(
        input_state=lambda: desktop, private_desktop=private_desktop,
    ))
    monkeypatch.setattr(monitor.pair, "environment", no_peer)
    monkeypatch.setattr(monitor, "observe", observe)

    capture = monitor.observe_pair(tmp_path / "candidate.exe", None, tmp_path / "adapter.exe",
                                   tmp_path / "workspace", archive)
    observed = None
    if failure == "contrast":
        with pytest.raises(OSError, match="contrast setup failed"):
            asyncio.run(capture)
    else:
        observed = asyncio.run(capture)

    receipt = json.loads((private_out / "observations.json").read_bytes())
    assert "OSError: peer setup failed" in receipt["issues"]
    assert json.loads((private_out / "frames.json").read_bytes()) == []
    assert json.loads((private_out / "plans.json").read_bytes())["named"]["schema"] == monitor.SCHEMA
    assert receipt["privateDesktop"] == json.loads((archive / "private-desktop.json").read_bytes())
    if failure == "contrast":
        assert "defaultLauncherControl" not in receipt
    else:
        assert observed is not None and observed["candidateNonInput"] == receipt
        assert receipt["defaultLauncherControl"] == contrast
    if failure == "close":
        assert receipt["privateDesktop"]["closeWinError"] == 170
        assert "the owned non-input desktop did not close" in receipt["issues"]
    else:
        assert receipt["privateDesktop"]["closed"] is True
