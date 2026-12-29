"""Offline checks for the owned mux client lifetime.

No process, no staged engine and no hosted runner: the "processes" here are
stand-ins that answer `wait()`, `kill()` and a writable stdin, and their logs are
files this test writes. What is exercised is the part the transport owns —
refusing a side it cannot attest, deriving the two launch shapes, reading each
process's own report, observing identities while they still exist, and draining
an owned lifetime without claiming a shutdown it did not see.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import psutil
import pytest

from . import native_protocol_mux as mux
from . import native_protocol_mux_transport as transport

PLATFORM = "windows-x64" if os.name == "nt" else "linux-x64"
RUNNER = "Windows" if PLATFORM == "windows-x64" else "Linux"
ENSURE = "2026-12-03T10:00:00Z [mcp-mux:1234abcd] shim startup step=ensure_daemon status=ok\n"
SPAWNED = (
    "2026-12-03T10:00:01Z [mcp-mux:1234abcd] shim startup step=daemon_spawn "
    "status=ok duration=1ms ipc={ipc}\n"
)


# ── stand-ins ────────────────────────────────────────────────────────────


class Stdin:
    def __init__(self):
        self.closed = False
        self.written: list[bytes] = []

    def write(self, data):
        self.written.append(data)

    async def drain(self):
        return None

    def close(self):
        self.closed = True

    async def wait_closed(self):
        return None


class Probe:
    """An owned process stand-in, with the birth and children the transport reads."""

    def __init__(self, pid: int, code: int = 0, *, children=(), stuck: bool = False):
        self.pid = pid
        self.code = code
        self.stuck = stuck
        self.returncode = None
        self.signals: list[int] = []
        self.stdin: Stdin | None = Stdin()
        self._children = list(children)

    async def wait(self) -> int:
        if self.stuck:
            await asyncio.sleep(3600)
        self.returncode = self.code
        return self.code

    def kill(self):
        self.signals.append(self.pid)
        self.stuck = False
        self.returncode = -9

    def is_running(self):
        return self.returncode is None

    def status(self):
        return psutil.STATUS_RUNNING if self.is_running() else psutil.STATUS_ZOMBIE

    def create_time(self):
        return 1000.0 + self.pid

    def name(self):
        return f"probe-{self.pid}"

    def children(self, recursive=True):
        return list(self._children)


def mux_receiver():
    process = SimpleNamespace(stdin=Stdin(), stdout=asyncio.StreamReader())
    return transport.MuxWire(process), process


def deliver(process, *messages):
    for message in messages:
        encoded = json.dumps({"jsonrpc": "2.0", **message}) + "\n"
        process.stdout.feed_data(encoded.encode())


def test_mux_receiver_correlates_overlapping_replies_and_answers_its_own_root():
    async def scenario():
        wire, process = mux_receiver()
        wire.roots = ({"uri": "file:///case-original", "name": "original"},)
        held = await wire.begin("tools/call", {"name": "evaluate", "arguments": {}})
        restart = await wire.begin("tools/call", {"name": "restart_debug", "arguments": {}})
        deliver(process, {"id": restart, "result": {"generation": "replacement"}},
                {"method": "notifications/resources/updated", "params": {"uri": "debug://state"}},
                {"id": held, "method": "roots/list"},
                {"id": held, "error": {"code": 0, "message": "Outcome unknown"}})
        assert (await wire.response(held))["error"]["message"] == "Outcome unknown"
        assert (await wire.response(restart))["result"] == {"generation": "replacement"}
        sent = list(map(json.loads, process.stdin.written))
        assert sent[-1] == {"jsonrpc": "2.0", "id": held, "result": {"roots": list(wire.roots)}}
        assert sum(frame.get("method") == "tools/call" for frame in sent) == 2

    asyncio.run(scenario())


def test_mux_eof_keeps_unanswered_requests_unknown_and_retains_one_late_reply():
    async def scenario():
        wire, process = mux_receiver()
        held = await wire.begin("tools/call", {"name": "evaluate", "arguments": {}})
        stop = await wire.begin("tools/call", {"name": "stop_debug", "arguments": {}})
        await wire.send(method="notifications/cancelled", params={"requestId": stop})
        original = {"id": stop, "error": {"code": 0, "message": "Request cancelled"}}
        deliver(process, original)
        process.stdout.feed_eof()
        observed = []
        assert await wire.through_eof(observed.append) == {
            "replied": {stop: {"jsonrpc": "2.0", **original}}, "unknown": [held],
        }
        assert observed == [{"jsonrpc": "2.0", **original}]
        assert len(process.stdin.written) == 3
        await transport.record_receiver_eof(wire)

    asyncio.run(scenario())


@pytest.mark.parametrize("defect", ["foreign", "duplicate"])
def test_mux_eof_does_not_accept_another_receivers_reply_or_a_duplicate(defect):
    async def scenario():
        wire, process = mux_receiver()
        request = await wire.begin("ping", {})
        reply = {"id": request, "result": {}}
        deliver(process, *([reply, reply] if defect == "duplicate" else [{**reply, "id": request + 1}]))
        process.stdout.feed_eof()
        with pytest.raises(ValueError, match="Unexpected or duplicate mux reply"):
            await wire.through_eof()

    asyncio.run(scenario())


class Table:
    """The pid table handed in place of psutil, so no real process is inspected."""

    def __init__(self, procs: dict, denied: set[int] | None = None):
        self.procs = procs
        self.denied = denied or set()

    def __call__(self, pid):
        if pid in self.denied:
            raise psutil.AccessDenied(pid)
        if pid not in self.procs:
            raise psutil.NoSuchProcess(pid)
        return self.procs[pid]


def quoted(value) -> str:
    """The Go `%q` form the shim logs an endpoint in."""
    return json.dumps(str(value))


def write(path, body: str) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def hosted(**overrides) -> dict:
    environ = {"RUNNER_ENVIRONMENT": "github-hosted", "RUNNER_OS": RUNNER}
    environ.update(overrides)
    return environ


def side_plan(tmp_path: Path, *, platform: str = PLATFORM) -> dict:
    """One derived side, of the shape `native_protocol_mux.derive` produces."""
    private = tmp_path / "r" / "p"
    temp = private / "t"
    private.mkdir(parents=True)
    temp.mkdir()
    space = mux.namespace(platform, temp)
    rows = []
    for client in transport.CLIENTS:
        journal = private / "e" / f"shim-{client}.log"
        rows.append(
            {
                "client": client,
                "cwd": str(private.parent / client),
                "project": str(private.parent / client / "j"),
                "marker": str(private.parent / client / "j" / f"{client.upper()}Marker.cs"),
                "argv": [str(tmp_path / "bin" / "mcp-mux"), "server", "--project", "j"],
                "env": {"HOME": str(private / "h"), "MCP_MUX_SHIM_LOG": str(journal)},
            }
        )
    return {
        "platform": platform,
        "namespace": space,
        "endpoint": mux.endpoint(space),
        "private": str(private),
        "clients": rows,
        "env": {"HOME": str(private / "h"), "PATH": "/bin"},
    }


def staged(tmp_path: Path, platform: str = PLATFORM) -> Path:
    binary = tmp_path / "bin" / mux.download(platform)[0]
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_bytes(b"")
    return binary


def admitted(tmp_path: Path) -> tuple[dict, dict]:
    plan = side_plan(tmp_path)
    return transport.admission(plan, staged(tmp_path), environ=hosted()), plan


def ready(tmp_path: Path, found: dict, plan: dict, *, ipc="/p/x.sock") -> None:
    """The logs and caller-owned markers a healthy side leaves before the journey."""
    write(plan["namespace"]["debugLog"], transport.DAEMON_STARTED + " " + found["control"] + "\n")
    for row in found["clients"]:
        write(row["env"]["MCP_MUX_SHIM_LOG"], SPAWNED.format(ipc=quoted(ipc)))
        Path(row["marker"]).parent.mkdir(parents=True, exist_ok=True)
        Path(row["marker"]).write_text("public class M {}\n", encoding="ascii")


def running(pid: int, **kwargs) -> Probe:
    """A probe that is already gone: `wait()` returns at once, `kill()` records itself."""
    return Probe(pid, **kwargs)


class Settling(Probe):
    """A probe that is only readable as gone after one settled poll."""

    def __init__(self, pid: int):
        super().__init__(pid)
        self.polls = 0

    def is_running(self):
        self.polls += 1
        return self.polls > 1


class Live(Probe):
    """A probe that keeps running until it is killed, for forced-cleanup checks."""

    def __init__(self, pid: int):
        super().__init__(pid, stuck=True)


# ── admission ────────────────────────────────────────────────────────────


def test_a_derived_side_of_this_platform_is_admitted(tmp_path):
    found, plan = admitted(tmp_path)
    assert found["platform"] == PLATFORM
    assert found["endpoint"] == plan["endpoint"]
    assert found["control"] == plan["namespace"]["control"]
    assert found["temp"] == plan["namespace"]["temp"]
    assert [row["client"] for row in found["clients"]] == ["a", "b"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"RUNNER_ENVIRONMENT": "self-hosted"},
        {"RUNNER_OS": "Linux" if RUNNER == "Windows" else "Windows"},
        {"RUNNER_OS": ""},
    ],
)
def test_a_side_that_is_not_the_disposable_runner_is_refused(tmp_path, overrides):
    with pytest.raises(ValueError, match="hosted runner|the runner is not"):
        transport.admission(side_plan(tmp_path), staged(tmp_path), environ=hosted(**overrides))


def test_qualified_mux_refuses_a_foreign_matrix_job(tmp_path):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"inputs": {
        "card": "NCD-047", "mode": "qualification", "scope": "candidate-assembled",
        "install_platform": "all", "read_profile": "both", "ui_batch": "all", "candidate_run": "",
    }}), encoding="utf-8")
    env = hosted(GITHUB_ACTIONS="true", GITHUB_JOB="candidate-debugger", GITHUB_EVENT_NAME="workflow_dispatch",
                 GITHUB_REPOSITORY="thebtf/netcoredbg-mcp", GITHUB_REF="refs/heads/task/NCD-047",
                 GITHUB_SHA="a" * 40, GITHUB_WORKFLOW_SHA="a" * 40, GITHUB_RUN_ID="47", GITHUB_RUN_ATTEMPT="1",
                 GITHUB_EVENT_PATH=str(event), CANDIDATE_MODE="qualification", CANDIDATE_SCOPE="candidate-assembled",
                 CANDIDATE_RUN="", RUNNER_ARCH="X64", INSTALL_PLATFORM=PLATFORM)
    plan, executable = side_plan(tmp_path), staged(tmp_path)
    assert transport.admission(plan, executable, environ=env)["platform"] == PLATFORM
    with pytest.raises(ValueError, match="debugger matrix job"):
        transport.admission(plan, executable, environ={**env, "GITHUB_JOB": "candidate-install"})


def test_a_namespace_outside_the_private_root_is_refused(tmp_path):
    plan = side_plan(tmp_path)
    plan["private"] = str(tmp_path / "elsewhere")
    with pytest.raises(ValueError, match="not inside this side's private root"):
        transport.admission(plan, staged(tmp_path), environ=hosted())


def other_platform() -> str:
    return "linux-x64" if PLATFORM == "windows-x64" else "windows-x64"


def test_a_plan_for_another_platform_is_refused(tmp_path):
    other = other_platform()
    # A short posix path keeps the AF_UNIX bound out of this refusal's way.
    private = PurePosixPath("/tmp/ncd/r/p")
    space = mux.namespace("linux-x64", private / "t")
    plan = {
        "platform": other,
        "namespace": space,
        "endpoint": mux.endpoint(space),
        "private": str(private),
        "clients": [{"client": client} for client in transport.CLIENTS],
        "env": {},
    }
    with pytest.raises(ValueError, match="can only be attested on that platform"):
        transport.admission(plan, staged(tmp_path, other), environ=hosted())


def test_a_side_without_the_derived_pieces_is_refused(tmp_path):
    plan = side_plan(tmp_path)
    del plan["namespace"]
    with pytest.raises(ValueError, match="one derived side"):
        transport.admission(plan, staged(tmp_path), environ=hosted())


def test_a_side_whose_clients_are_not_the_two_ordinary_ones_is_refused(tmp_path):
    plan = side_plan(tmp_path)
    plan["clients"] = plan["clients"][:1]
    with pytest.raises(ValueError, match="the transport drives clients"):
        transport.admission(plan, staged(tmp_path), environ=hosted())


def test_an_executable_that_is_not_the_staged_release_is_refused(tmp_path):
    other = tmp_path / "bin" / "mcp-mux-impostor"
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_bytes(b"")
    with pytest.raises(ValueError, match="not the mux release the plan staged"):
        transport.admission(side_plan(tmp_path), other, environ=hosted())


# ── launch shapes ────────────────────────────────────────────────────────


def test_the_daemon_is_this_side_s_foreground_daemon_only(tmp_path):
    found, _ = admitted(tmp_path)
    spec = transport.daemon_spec(found, tmp_path / "out")
    assert spec["argv"] == [found["executable"], "daemon"]
    assert spec["cwd"] == found["private"]
    assert spec["stdin"] == "devnull"
    assert spec["env"]["MCP_MUX_IDLE_TIMEOUT"] == transport.DAEMON_IDLE
    assert spec["env"]["MCP_MUX_OWNER_IDLE"] == transport.OWNER_IDLE
    assert spec["env"]["HOME"] == found["env"]["HOME"]


def test_a_client_is_launched_from_the_plan_with_only_the_guard_added(tmp_path):
    found, _ = admitted(tmp_path)
    row = found["clients"][0]
    spec = transport.shim_spec(row, tmp_path / "out")
    assert spec["argv"] == row["argv"]
    assert spec["cwd"] == row["cwd"]
    assert spec["stdin"] == "pipe"
    assert spec["env"][transport.LAUNCHER_GUARD] == "1"
    assert {
        key: value for key, value in spec["env"].items() if key != transport.LAUNCHER_GUARD
    } == row["env"]


# ── what the processes report ────────────────────────────────────────────


def test_only_the_endpoint_the_daemon_bound_is_accepted(tmp_path):
    _, plan = admitted(tmp_path)
    control = plan["namespace"]["control"]
    other = str(Path(control).with_name("mcp-mux-elsewhere.ctl.sock"))
    line = transport.DAEMON_STARTED + " {}\n"
    assert transport.announced(line.format(control), control) is True
    assert transport.announced(line.format(other), control) is False
    assert transport.announced("", control) is False


def test_a_daemon_that_exited_because_the_endpoint_was_taken_is_not_ready(tmp_path):
    _, plan = admitted(tmp_path)
    taken = f"another daemon is already running on {plan['namespace']['control']}, exiting\n"
    assert transport.announced(taken, plan["namespace"]["control"]) is False


def test_a_shim_spawn_outcome_keeps_the_owner_endpoint(tmp_path):
    outcome = transport.spawn_line(ENSURE + SPAWNED.format(ipc=quoted("/t/mcp-mux-abc.sock")))
    assert outcome["status"] == "ok"
    assert outcome["ipc"] == "/t/mcp-mux-abc.sock"
    assert transport.spawn_line(ENSURE) is None


def test_the_last_spawn_outcome_is_the_one_reported(tmp_path):
    log = SPAWNED.format(ipc=quoted("first")) + SPAWNED.format(ipc=quoted("second"))
    assert transport.spawn_line(log)["ipc"] == "second"


def test_an_owner_endpoint_is_attested_against_the_private_directory(tmp_path):
    temp = tmp_path / "r" / "p" / "t"
    temp.mkdir(parents=True)
    cases = ((temp / "mcp-mux-abc.sock", True), (tmp_path / "mcp-mux-abc.sock", False))
    for endpoint, expected in cases:
        found = transport.owner_binding("linux-x64", temp, SPAWNED.format(ipc=quoted(endpoint)))
        assert found["attested"] is expected
        assert found["endpoint"] == str(endpoint)
    outside = SPAWNED.format(ipc=quoted("/t"))
    assert transport.owner_binding("linux-x64", temp, outside)["attested"] is False


def test_a_windows_owner_endpoint_is_a_pipe_named_by_its_private_path(tmp_path):
    temp = tmp_path / "r" / "p" / "t"
    temp.mkdir(parents=True)
    inside = temp / "mcp-mux-abc.sock"
    found = transport.owner_binding("windows-x64", temp, SPAWNED.format(ipc=quoted(inside)))
    assert found["status"] == "ok"
    assert found["dial"] == "pipe"
    assert found["attested"] is True
    outside = transport.owner_binding(
        "windows-x64", temp, SPAWNED.format(ipc=quoted(tmp_path / "mcp-mux-abc.sock"))
    )
    assert outside["attested"] is False


def test_a_shim_that_logged_no_spawn_stays_unknown(tmp_path):
    found = transport.owner_binding("linux-x64", tmp_path, ENSURE)
    assert found["status"] is None and found["endpoint"] is None
    assert found["attested"] is None and found["dial"] is None
    assert "no spawn outcome" in found["reason"]


# ── owned lifetime ───────────────────────────────────────────────────────


def test_a_missing_marker_is_the_caller_s_to_create(tmp_path):
    found, _ = admitted(tmp_path)
    with pytest.raises(ValueError, match="marker for a is missing"):
        asyncio.run(transport.drive(found, None, tmp_path / "out"))


def test_the_journey_runs_after_both_clients_are_connected(tmp_path):
    found, plan = admitted(tmp_path)
    ready(tmp_path, found, plan)
    spawned, handed = [], []
    procs = {100: Probe(100), 101: Probe(101), 102: Probe(102)}

    async def spawn(spec):
        spawned.append(spec["role"])
        return procs[99 + len(spawned)]

    async def journey(wires, markers):
        handed.append((sorted(wires), sorted(markers)))
        await wires["a"].send(method="notifications/initialized", params={})
        return {"observedIsolation": True}

    report = asyncio.run(
        transport.drive(
            found, journey, tmp_path / "out", spawn=spawn, handle=Table(procs), residue_wait=0.3
        )
    )
    assert spawned == ["daemon", "shim-a", "shim-b"]
    assert handed == [(["a", "b"], ["a", "b"])]
    assert report["journey"] == {"observedIsolation": True}
    assert [row["role"] for row in report["processes"]] == ["daemon", "shim-a", "shim-b"]
    assert report["cleanup"]["forced"] == []
    assert report["cleanup"]["confirmed"] is True
    stored = json.loads((tmp_path / "out" / "wires.json").read_text())
    assert stored["endpoint"] == found["endpoint"]
    first = stored["clients"]["a"][0]
    assert first["direction"] == "sent"
    body = first["text"].encode("utf-8")
    assert first["bytes"] == len(body)
    assert first["sha256"] == hashlib.sha256(body).hexdigest()
    # The parent archives this report as-is, so it has to serialize without help.
    assert json.loads(json.dumps(report)) == report


def test_identities_are_observed_before_the_clients_are_released(tmp_path):
    found, plan = admitted(tmp_path)
    ready(tmp_path, found, plan)
    upstream, daemon = Probe(200), Probe(100, children=(Probe(200),))

    async def spawn(spec):
        return daemon if spec["role"] == "daemon" else Probe(101)

    async def journey(wires, markers):
        return {"observedIsolation": False, "reason": "stub"}

    procs = {100: daemon, 200: upstream, 101: Probe(101)}
    report = asyncio.run(
        transport.drive(
            found, journey, tmp_path / "out", spawn=spawn, handle=Table(procs), residue_wait=0.3
        )
    )
    assert [row["role"] for row in report["processes"]] == ["daemon", "upstream", "shim-a"]
    assert [row["role"] for row in report["launched"]] == ["shim-a", "shim-b"]
    assert report["processes"][0] == {
        "role": "daemon",
        "pid": 100,
        "birth": 1100.0,
        "name": "probe-100",
    }


def test_a_journey_failure_keeps_the_wire_and_the_cleanup_evidence(tmp_path):
    found, plan = admitted(tmp_path)
    ready(tmp_path, found, plan)
    shim = Probe(301)
    procs = {300: Probe(300), 301: shim}

    async def spawn(spec):
        return procs[300] if spec["role"] == "daemon" else shim

    async def journey(wires, markers):
        await wires["a"].send(method="notifications/initialized", params={})
        raise ValueError("the parent's own call was refused")

    with pytest.raises(ValueError, match="the parent's own call was refused"):
        asyncio.run(
            transport.drive(
                found, journey, tmp_path / "out", spawn=spawn, handle=Table(procs), residue_wait=0.3
            )
        )
    failure = json.loads((tmp_path / "out" / "failure.json").read_text())
    assert failure["error"].startswith("ValueError: the parent's own call was refused")
    assert {row["role"] for row in failure["launched"]} == {"shim-a", "shim-b"}
    assert [row["role"] for row in failure["processes"]][0] == "daemon"
    assert failure["cleanup"]["confirmed"] is True
    assert "daemon started" in failure["streams"]["debugLog"]["tail"]
    assert set(failure["streams"]) == {
        "daemon.stdout",
        "daemon.stderr",
        "debugLog",
        "shim-a",
        "shim-b",
    }
    stored = json.loads((tmp_path / "out" / "wires.json").read_text())
    assert stored["clients"]["a"], "the refused journey left no frame of its own"


def test_a_daemon_that_does_not_exit_is_forced_and_unconfirmed(tmp_path):
    found, plan = admitted(tmp_path)
    ready(tmp_path, found, plan)
    daemon, shim = Live(400), Probe(401)

    async def spawn(spec):
        return daemon if spec["role"] == "daemon" else shim

    async def journey(wires, markers):
        return {"observedIsolation": True}

    procs = {400: daemon, 401: shim}
    report = asyncio.run(
        transport.drive(
            found, journey, tmp_path / "out", spawn=spawn, handle=Table(procs), timeout=0.1
        )
    )
    assert daemon.signals == [400]
    assert report["cleanup"]["forced"] == [400]
    assert report["cleanup"]["confirmed"] is False


def test_a_surviving_child_is_reported_and_unconfirmed(tmp_path):
    """The daemon's own upstream is not signalled; it stays visible as residue."""
    found, plan = admitted(tmp_path)
    ready(tmp_path, found, plan)
    upstream = Live(410)
    daemon = Probe(400, children=(upstream,))
    shim = Probe(401)

    async def spawn(spec):
        return daemon if spec["role"] == "daemon" else shim

    async def journey(wires, markers):
        return {"observedIsolation": True}

    procs = {400: daemon, 410: upstream, 401: shim}

    report = asyncio.run(
        transport.drive(
            found, journey, tmp_path / "out", spawn=spawn, handle=Table(procs), residue_wait=0.3
        )
    )
    assert report["cleanup"]["alive"] == [410]
    assert report["cleanup"]["forced"] == []
    assert report["cleanup"]["confirmed"] is False


def test_an_unreadable_process_is_unknown_and_unconfirmed(tmp_path):
    found, plan = admitted(tmp_path)
    ready(tmp_path, found, plan)
    child, shim = Probe(420), Probe(401)
    daemon = Probe(400, children=(child,))
    procs = {400: daemon, 420: child, 401: shim}

    async def spawn(spec):
        return daemon if spec["role"] == "daemon" else shim

    async def journey(wires, markers):
        return {"observedIsolation": True}

    report = asyncio.run(
        transport.drive(
            found,
            journey,
            tmp_path / "out",
            spawn=spawn,
            handle=Table(procs, denied={420}),
            residue_wait=0.3,
        )
    )
    assert report["cleanup"]["unknown"] == [420]
    assert report["cleanup"]["confirmed"] is False


def test_a_shim_that_exited_before_connecting_stops_the_capture(tmp_path):
    found, plan = admitted(tmp_path)
    ready(tmp_path, found, plan)
    live, dead = Probe(500), Probe(501)
    dead.returncode = 1

    async def spawn(spec):
        return dead if spec["role"] == "shim-b" else live

    async def journey(wires, markers):
        raise AssertionError("the journey must not start with a client that already exited")

    procs = {500: live, 501: dead}
    with pytest.raises(ValueError, match="b exited with 1 before it could connect"):
        asyncio.run(
            transport.drive(
                found,
                journey,
                tmp_path / "out",
                spawn=spawn,
                handle=Table(procs),
                residue_wait=0.2,
            )
        )
    failure = json.loads((tmp_path / "out" / "failure.json").read_text())
    assert failure["cleanup"]["confirmed"] is True
    assert [row["role"] for row in failure["launched"]] == ["shim-a", "shim-b"]


def test_the_owner_is_only_named_after_the_journey_initializes(tmp_path):
    """The handshake starts with the client's frame, so no shim log exists yet."""
    found, plan = admitted(tmp_path)
    write(plan["namespace"]["debugLog"], transport.DAEMON_STARTED + " " + found["control"] + "\n")
    for row in found["clients"]:
        Path(row["marker"]).parent.mkdir(parents=True, exist_ok=True)
        Path(row["marker"]).write_text("public class M {}\n", encoding="ascii")
    daemon, shim = Probe(600), Probe(601)
    procs = {600: daemon, 601: shim}

    async def spawn(spec):
        return daemon if spec["role"] == "daemon" else shim

    async def journey(wires, markers):
        for row in found["clients"]:
            # The owner endpoint the shim reports exists only from here on.
            write(row["env"]["MCP_MUX_SHIM_LOG"], SPAWNED.format(ipc=quoted("/p/x.sock")))
        return {"observedIsolation": True}

    report = asyncio.run(
        transport.drive(
            found,
            journey,
            tmp_path / "out",
            spawn=spawn,
            handle=Table(procs),
            residue_wait=0.2,
        )
    )
    assert report["owners"]["a"]["status"] == "ok"
    assert report["owners"]["b"]["status"] == "ok"
    assert report["cleanup"]["confirmed"] is True
