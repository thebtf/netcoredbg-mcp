"""Data-only controls for distinguishing actual named v1 evidence from nearby routes."""

from copy import deepcopy
from pathlib import Path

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


@pytest.mark.parametrize("changed", ["none", "no-step", "monitor", "wrong-reason", "extra-step"])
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
PRIVATE_OBSERVER = {"station": "WinSta0", "tid": 20, "outsideTid": 21, "attached": True,
                    "desktop": PRIVATE_DESKTOP}
PRIVATE_PEER = {"pid": 12, "create_time": 2.0}


@pytest.mark.parametrize("change", [
    {"attached": False, "attachWinError": 5}, {"station": "Service-0x0-3e7$"}, {"tid": 21}, {"outsideTid": None},
    {"desktop": {"name": "Default", "receivesInput": True}},
    {"desktop": {"name": "ncd044-private", "receivesInput": True}}, {"desktop": None},
])
def test_private_inspector_requires_attachment_and_its_own_non_input_desktop(change):
    assert monitor.private_inspector_admitted(PRIVATE_OBSERVER, PRIVATE_DESKTOP)
    assert not monitor.private_inspector_admitted({**PRIVATE_OBSERVER, **change}, PRIVATE_DESKTOP)


@pytest.mark.parametrize("change", [
    ({"observer": {**PRIVATE_OBSERVER, "attached": False}}, "inspector"),
    ({"pid": 13}, "original installed peer"),
    ({"createTime": 3.0}, "original installed peer"),
    ({"createTimeAfter": 3.0}, "original installed peer"),
    ({"liveBefore": False}, "original installed peer"),
    ({"liveAfter": False}, "original installed peer"),
    ({"targetQueryError": {"type": "PermissionError"}}, "could not finish querying"),
    ({"threads": {}, "unavailableThreads": {"7": 5}}, "independent target desktop binding"),
    ({"threads": {"20": PRIVATE_DESKTOP}}, "independent target desktop binding"),
    ({"threads": {"7": PRIVATE_DESKTOP, "8": {"name": "Default", "receivesInput": True}}}, "different desktop"),
])
def test_private_desktop_proof_rejects_unknown_or_wrong_original_target(change):
    altered, message = change
    observation = {"observer": PRIVATE_OBSERVER, "pid": 12, "createTime": 2.0, "createTimeAfter": 2.0,
                   "threads": {"7": PRIVATE_DESKTOP}, "unavailableThreads": {},
                   "liveBefore": True, "liveAfter": True}
    monitor.require_private_desktop(observation, PRIVATE_PEER, PRIVATE_DESKTOP)
    with pytest.raises(ValueError, match=message):
        monitor.require_private_desktop({**observation, **altered}, PRIVATE_PEER, PRIVATE_DESKTOP)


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
@pytest.mark.parametrize("unavailable", [False, True])
def test_wrong_or_unknown_desktop_prevents_named_run(tmp_path, monkeypatch, moves_after_validation, unavailable):
    import asyncio
    from contextlib import asynccontextmanager, contextmanager
    from types import SimpleNamespace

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
    async def private_peer(*args):
        yield SimpleNamespace(pid=12)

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

    def inspect(peer):
        initial = moves_after_validation and not calls
        current = PRIVATE_DESKTOP if initial else desktop["input"]
        unknown = unavailable and not initial
        return {"observer": PRIVATE_OBSERVER, "pid": peer.pid, "createTime": 2.0, "createTimeAfter": 2.0,
                "liveBefore": True, "liveAfter": True, "threads": {} if unknown else {"7": current},
                "unavailableThreads": {"7": 5} if unknown else {}}

    windows = SimpleNamespace(watch_canary=watch, input_state=lambda: desktop, start_private_peer=private_peer,
                              system_directory=lambda: r"C:\Windows\System32")
    monkeypatch.setattr(monitor.pair, "environment", lambda *args: {})
    monkeypatch.setattr(monitor.pair, "require_no_python", lambda env: [])
    monkeypatch.setattr(monitor.smoke, "Owned", lambda *args: SimpleNamespace(
        bind=lambda pid: None, capture=lambda: None, rows={(12, 2.0): identity}))
    monkeypatch.setattr(monitor.smoke, "Peer", Peer)
    monkeypatch.setattr(monitor.smoke, "close_peer", close)
    row = asyncio.run(monitor.observe("candidate", executable, tmp_path / "adapter.exe", tmp_path / "workspace",
                                       tmp_path / "evidence", windows, desktop,
                                       private=monitor.PrivateDesktop(PRIVATE_DESKTOP, inspect)))
    assert calls == ([monitor.smoke.VALIDATE] if moves_after_validation else [])
    assert row["canary"]["eof"] == row["canary"]["seed"]
    message = ("no independent target desktop binding" if unavailable else "observed on a different desktop")
    (issue,) = row["issues"]
    assert message in issue
