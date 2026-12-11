"""Exercise the display handoff and retirement with data only, without starting PowerShell."""

import asyncio
import json
import subprocess
import time
from os import environ
from types import SimpleNamespace
from uuid import UUID

import pytest

from . import native_ui_qualification_display as display

LEASE = "7a3cdfe21e5b4c6699ae734297d065aa"
LEGACY_IMAGE = ("win25", "20261203.1")
HOSTED_IMAGE = ("win25-vs2026", "20261207.335.1")
STAMP = {"runId": 48250650099, "attempt": 1, "jobId": 148119920134, "sourceSha": "a" * 40}
IDENTITY = {
    "leaseId": LEASE,
    "controllerPid": "412",
    "runId": "48250650099",
    "attempt": "1",
    "jobId": "148119920134",
    "sha": "a" * 40,
}


def observed_pair():
    return [
        {
            "Name": "original",
            "Primary": True,
            "Left": 0,
            "Top": 0,
            "Right": 1024,
            "Bottom": 768,
            "Dpi": 96,
            "Monitor": 10,
            "Hwnd": 100,
            "Interfaces": ["original-interface"],
            "ObserverError": None,
            "ObserverCloseError": None,
        },
        {
            "Name": "offset",
            "Primary": False,
            "Left": 1024,
            "Top": 0,
            "Right": 4864,
            "Bottom": 2160,
            "Dpi": 288,
            "Monitor": 11,
            "Hwnd": 101,
            "Interfaces": [r"\\?\DISPLAY#NCDD031#owned"],
            "ObserverError": None,
            "ObserverCloseError": None,
        },
    ]


def terminal_trace(state, runner_image):
    return {
        "status": "DISPLAY_LIFETIME_" + state.upper(),
        "mode": "guest-publisher",
        "runner": {
            "environment": "github-hosted",
            "job": "parity",
            "image": runner_image[0],
            "imageVersion": runner_image[1],
            "architecture": "X64",
            **{key: IDENTITY[key] for key in ("runId", "attempt", "jobId", "sha")},
        },
        "edid": {"admission": "ADMITTED", "hardwareId": "NCDD031"},
        "lifetime": {
            "identity": IDENTITY.copy(),
            "pair": observed_pair(),
            "release": state,
            "afterRelease": observed_pair(),
        },
        "before": observed_pair()[:1],
        "during": observed_pair(),
        "after": observed_pair()[:1],
        "cleanup": {
            "status": "completed",
            "errors": [],
            "deviceAbsent": True,
            "packageAbsent": True,
            "layoutRestored": True,
        },
        "pnp": {
            "registerState": "registered",
            "started": True,
            "instanceId": "ROOT\\MttVDD\\" + LEASE,
            "publishedInf": "oem12.inf",
            "stage": {"nativeStatus": "copied", "publishedInf": "oem12.inf"},
        },
        "publisher": {
            "policy": "guest-only-leaf",
            "store": r"LocalMachine\TrustedPublisher",
            "signerSha256": "b" * 64,
            "presentAtStaging": True,
            "baselineRestored": True,
            "presentBefore": False,
            "presentAfter": False,
            "addState": "owned",
            "removeState": "removed",
        },
    }


def write_json(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


class DataController:
    pid = 412

    def __init__(self, root, runner_image=LEGACY_IMAGE):
        self.root = root
        self.runner_image = runner_image
        self.ready_identity = IDENTITY.copy()
        self.pair = observed_pair()
        self.mutate_trace = None
        self.exit_override = None
        self.exited = None
        self.release = None

    def start(self, *_args, **_kwargs):
        write_json(
            self.root / "ready.json",
            {"identity": self.ready_identity, "pair": self.pair, "deadline": time.perf_counter() + 500},
        )
        return self

    def poll(self):
        return self.exited

    def wait(self, timeout):
        self.release = json.loads((self.root / "release.json").read_bytes())
        state = self.release["state"]
        trace = terminal_trace(state, self.runner_image)
        if self.mutate_trace:
            self.mutate_trace(trace)
        write_json(self.root / "display-topology.json", trace)
        if isinstance(self.exit_override, BaseException):
            raise self.exit_override
        self.exited = (
            self.exit_override if self.exit_override is not None else int(state == "aborted")
        )
        return self.exited


@pytest.fixture
def hosted_data(tmp_path, monkeypatch, request):
    runner_image = getattr(request, "param", LEGACY_IMAGE)
    scratch = tmp_path / "native-replacement-48250650099-1"
    scratch.mkdir()
    boundary = {**STAMP, "scratch": scratch, "runnerImage": ":".join(runner_image)}
    prepared = SimpleNamespace(boundary=boundary, scratch=scratch)
    controller = DataController(scratch / "hosted-display", runner_image)
    monkeypatch.setenv("ImageOS", runner_image[0])
    monkeypatch.setenv("ImageVersion", runner_image[1])
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("PARITY_JOB_ID", IDENTITY["jobId"])
    def admit_current_runner(_):
        return {**boundary, "runnerImage": f'{environ["ImageOS"]}:{environ["ImageVersion"]}'}

    monkeypatch.setattr(display, "admitted_run", admit_current_runner)
    monkeypatch.setattr(display, "uuid4", lambda: UUID(hex=LEASE))
    monkeypatch.setattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 512, raising=False)
    monkeypatch.setattr(subprocess, "Popen", controller.start)
    return prepared, scratch / "evidence", controller


@pytest.mark.parametrize("hosted_data", [LEGACY_IMAGE, HOSTED_IMAGE], indirect=True)
def test_one_live_pair_until_caller_releases_and_reads_restored_trace(hosted_data):
    prepared, output, controller = hosted_data
    with display.live_display(prepared, output) as active:
        assert active.pair == tuple(observed_pair())
        assert controller.poll() is None and not (controller.root / "release.json").exists()
        assert not active.trace.exists()
    assert controller.release == {"identity": IDENTITY, "state": "completed"}
    assert active.trace == output / "display-topology.json"
    trace = json.loads(active.trace.read_bytes())
    assert trace["after"] == observed_pair()[:1]
    assert f'{trace["runner"]["image"]}:{trace["runner"]["imageVersion"]}' == prepared.boundary["runnerImage"]


@pytest.mark.parametrize(
    "runner_image", [("win25-vs2026", "20261203.1"), ("win25", "20261207.335.1"), ("win25", None)],
)
def test_display_refuses_a_retired_trace_with_a_mixed_image_identity(hosted_data, runner_image):
    prepared, output, controller = hosted_data
    controller.mutate_trace = lambda trace: trace["runner"].update(
        image=runner_image[0], imageVersion=runner_image[1],
    )
    with pytest.raises(ValueError, match="display trace.*runner image or version"):
        with display.live_display(prepared, output) as active:
            assert active.pair == tuple(observed_pair())
    assert controller.release == {"identity": IDENTITY, "state": "completed"}
    assert active.trace.read_bytes() == (controller.root / active.trace.name).read_bytes()


def test_display_refuses_to_start_on_a_different_image_version(hosted_data, monkeypatch):
    prepared, output, controller = hosted_data
    monkeypatch.setenv("ImageVersion", "20261207.335.1")
    with pytest.raises(ValueError, match="installed pair belongs to another hosted run"):
        with display.live_display(prepared, output):
            pytest.fail("started a display lease on a different image version")
    assert not controller.root.exists()


@pytest.mark.parametrize("geometry", [{"Dpi": 144}, {"Right": 3584}])
def test_display_rejects_pointer_ready_topology_that_cannot_supply_raster(hosted_data, geometry):
    prepared, output, controller = hosted_data
    controller.pair[1].update(geometry)

    def retain_observed_layout(trace):
        trace["lifetime"]["pair"] = trace["lifetime"]["afterRelease"] = trace["during"] = controller.pair

    controller.mutate_trace = retain_observed_layout
    with pytest.raises(ValueError, match="offset 3840x2160 secondary at 288 DPI") as failure:
        with display.live_display(prepared, output):
            pytest.fail("ineligible display reached the integrated capture")
    assert failure.value.__cause__ is None
    assert controller.release == {"identity": IDENTITY, "state": "aborted"}
    trace = json.loads((output / "display-topology.json").read_bytes())
    assert trace["during"] == controller.pair and trace["after"] == controller.pair[:1]


def test_caller_exception_signals_abort_waits_and_preserves_trace(hosted_data):
    prepared, output, controller = hosted_data
    with pytest.raises(RuntimeError, match="pointer failed") as failure:
        with display.live_display(prepared, output) as active:
            raise RuntimeError("pointer failed")
    assert failure.value.__cause__ is None
    assert controller.release == {"identity": IDENTITY, "state": "aborted"}
    assert controller.poll() == 1
    assert json.loads(active.trace.read_bytes())["status"] == "DISPLAY_LIFETIME_ABORTED"


def test_foreign_readiness_is_never_yielded(hosted_data):
    prepared, output, controller = hosted_data
    controller.ready_identity["jobId"] = "9000"
    with pytest.raises(ValueError, match="foreign or malformed display readiness"):
        with display.live_display(prepared, output):
            pytest.fail("released the foreign monitor pair to a consumer")
    assert controller.release == {"identity": IDENTITY, "state": "aborted"}
    assert (output / "display-topology.json").is_file()


@pytest.mark.parametrize(
    "corruption", ["layout", "live-layout", "monitor", "publisher", "device", "identity", "process", "timeout"]
)
def test_context_cannot_complete_without_owned_restoration(hosted_data, corruption):
    prepared, output, controller = hosted_data
    mutations = {
        "layout": lambda trace: trace["after"].extend(observed_pair()[1:]),
        "live-layout": lambda trace: trace["lifetime"]["afterRelease"][1].update(Dpi=144),
        "monitor": lambda trace: trace["lifetime"]["afterRelease"][1].update(Monitor=77),
        "publisher": lambda trace: trace["publisher"].update(presentAfter=True),
        "device": lambda trace: trace["pnp"].update(instanceId=r"ROOT\MttVDD\foreign"),
        "identity": lambda trace: trace["lifetime"]["identity"].update(controllerPid="999"),
    }
    controller.mutate_trace = mutations.get(corruption)
    if corruption == "process":
        controller.exit_override = 1
    if corruption == "timeout":
        controller.exit_override = subprocess.TimeoutExpired("data controller", 150)
    expected = subprocess.TimeoutExpired if corruption == "timeout" else ValueError
    with pytest.raises(expected):
        with display.live_display(prepared, output) as active:
            assert active.pair == tuple(observed_pair())
    assert active.trace.read_bytes() == (controller.root / active.trace.name).read_bytes()


def test_display_uses_the_controller_counter_not_the_uptime_clock(tmp_path, monkeypatch):
    controller = DataController(tmp_path)
    monkeypatch.setattr(display, "time", SimpleNamespace(
        monotonic=lambda: 90_000.0, perf_counter=lambda: 1_000.0,
    ))
    ready = tmp_path / "ready.json"
    write_json(ready, {"identity": IDENTITY, "pair": observed_pair(), "deadline": 1200.0})
    pair, deadline = display._wait_for_pair(controller, ready, IDENTITY)
    active = display.LiveDisplay(tuple(pair), tmp_path / "trace", controller, deadline)

    async def capture():
        return "captured"

    assert asyncio.run(active.capture(capture)) == "captured"


def test_expiring_display_cancels_capture_before_aborting_the_lease(hosted_data, monkeypatch):
    monkeypatch.delattr(asyncio, "timeout", raising=False)
    prepared, output, controller = hosted_data
    entered = []

    async def cell():
        entered.append("capture")
        try:
            await asyncio.Event().wait()
        finally:
            assert not (controller.root / "release.json").exists()
            entered.append("cleanup")

    with pytest.raises(asyncio.TimeoutError):
        with display.live_display(prepared, output) as active:
            start = active.deadline - display._CLEANUP_RESERVE_SECONDS - 0.02
            monkeypatch.setattr(display, "time", SimpleNamespace(perf_counter=lambda: start))
            asyncio.run(active.capture(cell))
    assert entered == ["capture", "cleanup"]
    assert controller.release == {"identity": IDENTITY, "state": "aborted"}


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["read", "wait", "timeout"])
async def test_installed_raster_drains_and_checks_inventory_even_if_capture_is_cancelled(tmp_path, monkeypatch, phase):
    from . import native_raster_qualification as raster

    receiving, finish = asyncio.Event(), asyncio.Event()
    observed = []

    class Child:
        pid = 62

    child = Child()

    async def blocked(stage):
        if stage == phase:
            receiving.set()
            await finish.wait()

    class Peer:
        pid = 61
        returncode = None

        def __init__(self):
            self.stdin = SimpleNamespace(close=lambda: observed.append("eof"))
            self.stdout = SimpleNamespace(read=self.read)

        async def read(self):
            if phase == "timeout":
                raise TimeoutError("stdout did not drain")
            await blocked("read")
            return b""

        async def wait(self):
            await blocked("wait")
            if self.returncode is None:
                self.returncode = 0
            return self.returncode

        def kill(self):
            observed.append("killed")
            self.returncode = 1

    async def spawn(*_, **_kwargs):
        return Peer()

    async def scenario(*_):
        return None

    def wait_children(processes, *, timeout):
        assert [process.pid for process in processes] == [62]
        observed.append("checked child")
        return processes, []

    monkeypatch.setattr(raster.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(raster.subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    monkeypatch.setattr(raster.psutil, "Process", lambda _pid: SimpleNamespace(children=lambda **_: [child]))
    monkeypatch.setattr(raster.psutil, "wait_procs", wait_children)
    monkeypatch.setattr(raster, "bundle_processes", lambda _: [])

    def check_watched(_):
        observed.append("checked installed images")
        return []

    monkeypatch.setattr(raster.stock_observer, "bundle_processes", check_watched)
    monkeypatch.setattr(raster, "scenario", scenario)
    monkeypatch.setattr(raster.pair, "environment", lambda *_: {})
    output = tmp_path / "evidence"
    task = asyncio.create_task(raster.observe(tmp_path / "peer.exe", tmp_path / "bridge.exe", tmp_path / "debugger.exe",
                                              tmp_path / "fixture.dll", tmp_path / "scratch", output, {}))
    if phase == "timeout":
        with pytest.raises(TimeoutError, match="stdout did not drain"):
            await task
        assert observed == ["eof", "killed", "checked child", "checked installed images"]
    else:
        await asyncio.wait_for(receiving.wait(), 1)
        task.cancel()
        finish.set()
        with pytest.raises(asyncio.CancelledError) as cancelled:
            await task
        assert cancelled.value.__cause__ is None
        assert observed == ["eof", "checked child", "checked installed images"]
    assert (output / "frames.json").is_file()
    assert not (output / "summary.json").exists()


def test_display_never_starts_a_cell_without_its_cleanup_budget(hosted_data, monkeypatch):
    prepared, output, controller = hosted_data
    monkeypatch.setattr(display, "_CLEANUP_RESERVE_SECONDS", 501)

    async def cell():
        pytest.fail("capture started without time for its cleanup")

    with pytest.raises(TimeoutError, match="no time for another capture"):
        with display.live_display(prepared, output) as active:
            asyncio.run(active.capture(cell))
    assert controller.release == {"identity": IDENTITY, "state": "aborted"}


def test_foreign_output_and_reused_session_do_not_overwrite_evidence(hosted_data, tmp_path):
    prepared, output, controller = hosted_data
    with pytest.raises(ValueError, match="stay in the admitted scratch"):
        with display.live_display(prepared, tmp_path / "foreign"):
            pytest.fail("yielded a pair for an unowned output")
    assert not controller.root.exists()
    controller.root.mkdir()
    ready = controller.root / "ready.json"
    ready.write_text("stale receipt", encoding="utf-8")
    with pytest.raises(FileExistsError):
        with display.live_display(prepared, output):
            pytest.fail("yielded a pair for a reused session")
    assert ready.read_text(encoding="utf-8") == "stale receipt"
