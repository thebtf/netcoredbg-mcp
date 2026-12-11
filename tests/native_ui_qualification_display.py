"""Keep one independently admitted display pair live for integrated pointer and raster cases."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from .installed_reference_consumer import require
from .native_physical_click_consumer import Display, require_extended_pair
from .native_raster_receipt import _display_cleanup, _display_layout, prepared_display
from .native_ui_qualification_pair import PreparedPair, admitted_run

_CONTROLLER = Path(__file__).resolve().with_name("Invoke-HostedDisplayTopology.ps1")
_STARTUP_SECONDS = 150
_RETIRE_SECONDS = 150
_LEASE_SECONDS = 720
# Pointer cleanup can spend 40 seconds each on the peer and decoy before restoration can begin.
_CLEANUP_RESERVE_SECONDS = 100


@dataclass(frozen=True)
class LiveDisplay:
    """Observer rows in primary, secondary order, plus the destination of the final trace."""

    pair: tuple[dict, dict]
    trace: Path
    controller: subprocess.Popen
    deadline: float

    async def capture(self, operation, *args, **kwargs):
        require(self.controller.poll() is None, "display controller exited before capture")
        remaining = self.deadline - time.perf_counter() - _CLEANUP_RESERVE_SECONDS
        if remaining <= 0:
            raise TimeoutError("display lease has no time for another capture and its cleanup")
        async with asyncio.timeout(remaining):
            return await operation(*args, **kwargs)


def _wait_for_pair(controller, ready: Path, identity: dict) -> tuple[list[dict], float]:
    deadline = time.monotonic() + _STARTUP_SECONDS
    while time.monotonic() < deadline:
        require(controller.poll() is None, "display controller exited before readiness")
        if ready.exists():
            require(
                ready.is_file() and not ready.is_symlink() and ready.stat().st_size <= 32768,
                "invalid display ready file",
            )
            message = json.loads(ready.read_bytes())
            require(
                isinstance(message, dict)
                and message.keys() == {"identity", "pair", "deadline"}
                and message["identity"] == identity,
                "foreign or malformed display readiness",
            )
            expires = message["deadline"]
            # On Windows, CPython 3.12 perf_counter and the controller both use QPC.
            require(type(expires) in (int, float) and 0 < expires - time.perf_counter() <= _LEASE_SECONDS,
                    "invalid monotonic display deadline")
            pair = message["pair"]
            _live_layout(pair)
            require(
                len(pair) == 2 and pair[0]["Primary"] and not pair[1]["Primary"],
                "expected one observed primary and one observed secondary display",
            )
            require(
                all(type(row.get("Monitor")) is int for row in pair),
                "missing observed monitor handles",
            )
            require_extended_pair(*(Display.from_witness(row) for row in pair))
            interfaces = pair[1]["Interfaces"]
            require(
                len(interfaces) == 1
                and interfaces[0].upper().startswith("\\\\?\\DISPLAY#NCDD031#")
                and interfaces[0] not in pair[0]["Interfaces"],
                "the offset display is not the owned descriptor",
            )
            require(
                controller.poll() is None, "display controller exited before acquiring the pair"
            )
            return pair, expires
        time.sleep(0.1)
    raise TimeoutError("display controller did not publish readiness before its deadline")


def _live_layout(rows):
    layout = _display_layout(rows)
    require(all(type(row.get("Monitor")) is int and row["Monitor"] > 0 for row in rows),
            "missing observed monitor handles")
    require(len({row["Monitor"] for row in rows}) == len(rows), "duplicate observed monitor handles")
    return {row["Name"]: (*layout[row["Name"]], row["Monitor"]) for row in rows}


def _verify_retirement(
    trace: dict, identity: dict, runner_image: tuple[str, str], active: dict, state: str
) -> None:
    expected_status = (
        "DISPLAY_LIFETIME_COMPLETED" if state == "completed" else "DISPLAY_LIFETIME_ABORTED"
    )
    require(
        isinstance(trace, dict)
        and trace.get("status") == expected_status
        and trace.get("mode") == "guest-publisher",
        "the owned display lifetime did not finish cleanly",
    )
    runner, lifetime, edid = (trace.get(key) for key in ("runner", "lifetime", "edid"))
    if not (
        isinstance(runner, dict)
        and runner.get("job") == "parity"
        and runner.get("environment") == "github-hosted"
        and runner.get("architecture") == "X64"
        and all(runner.get(key) == identity[key] for key in ("runId", "attempt", "jobId", "sha"))
        and isinstance(lifetime, dict)
        and lifetime.get("identity") == identity
        and lifetime.get("release") == state
    ):
        raise ValueError("final display trace is not from the caller's hosted run and controller")
    require(
        (runner.get("image"), runner.get("imageVersion")) == runner_image,
        "final display trace has a different runner image or version",
    )
    require(
        isinstance(edid, dict)
        and edid.get("admission") == "ADMITTED"
        and edid.get("hardwareId") == "NCDD031",
        "final display trace lost its descriptor admission",
    )
    require(
        _live_layout(lifetime.get("pair")) == active
        and _live_layout(trace.get("during")) == active
        and _live_layout(lifetime.get("afterRelease")) == active,
        "the live layout changed before release",
    )
    baseline = {name: row[:-1] for name, row in active.items() if row[0]}
    require(
        _display_layout(trace.get("before")) == baseline
        and _display_layout(trace.get("after")) == baseline,
        "the independently observed baseline was not restored",
    )
    instance, _, _ = _display_cleanup(trace)
    expected_instance = "ROOT\\MttVDD\\" + identity["leaseId"]
    require(
        isinstance(instance, str) and instance.casefold() == expected_instance.casefold(),
        "the retired device does not belong to this display lease",
    )


def _retire(
    controller, root: Path, trace: Path, identity: dict, runner_image: tuple[str, str],
    state: str, active: dict | None,
) -> None:
    notified = controller.poll() is None
    raw = None
    try:
        if notified:
            release = root / "release.json"
            require(
                not release.exists() and not release.is_symlink(),
                "display release signal already exists",
            )
            pending = root / "release.pending"
            with pending.open("x", encoding="utf-8") as stream:
                json.dump({"identity": identity, "state": state}, stream)
            pending.rename(release)
    finally:
        try:
            # Do not kill the controller on timeout: its finally block owns exact retirement.
            exit_code = controller.wait(timeout=_RETIRE_SECONDS)
        finally:
            checkpoint = root / trace.name
            if checkpoint.is_file() and not checkpoint.is_symlink():
                raw = checkpoint.read_bytes()
                with trace.open("xb") as stream:
                    stream.write(raw)
    if active is not None:
        if not notified or exit_code != (0 if state == "completed" else 1) or raw is None:
            raise ValueError("display controller did not acknowledge release and retire cleanly")
        _verify_retirement(json.loads(raw), identity, runner_image, active, state)


@contextmanager
def live_display(prepared: PreparedPair, output: Path):
    """Yield an owned display pair while the already open PreparedPair stays with the caller.

    ``output`` is an evidence directory in the admitted scratch. The context copies the last
    owned checkpoint to ``display.trace`` even on failure if one exists. Only a normal context
    exit certifies that the controller exited after release and independently observed restoration.
    """
    boundary = prepared.boundary
    require(
        os.environ.get("GITHUB_RUN_ATTEMPT") == "1"
        and os.environ.get("PARITY_JOB_ID") == str(boundary["jobId"]),
        "the display requires the first hosted Windows 2025 job with its exact job ID",
    )
    require(
        admitted_run(boundary["sourceSha"]) == boundary and prepared.scratch == boundary["scratch"],
        "the installed pair belongs to another hosted run",
    )
    image, version = boundary["runnerImage"].split(":", 1)
    runner_image = (image, version)
    root = prepared.scratch / "hosted-display"
    output = Path(output).resolve()
    require(
        output.is_relative_to(prepared.scratch) and not output.is_relative_to(root),
        "display evidence must stay in the admitted scratch outside the controller directory",
    )
    trace = output / "display-topology.json"
    require(not trace.exists() and not trace.is_symlink(), "a display trace already exists")
    root.mkdir()
    output.mkdir(parents=True, exist_ok=True)
    lease = uuid4().hex
    with (output / "display-controller.log").open("xb") as log:
        controller = subprocess.Popen(
            [
                "pwsh",
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-File",
                str(_CONTROLLER),
                "-Mode",
                "guest-publisher",
                "-LeaseId",
                lease,
            ],
            cwd=_CONTROLLER.parent.parent,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )
    identity = {key: str(boundary[key]) for key in ("runId", "attempt", "jobId")}
    identity.update(leaseId=lease, controllerPid=str(controller.pid), sha=boundary["sourceSha"])
    active = None
    try:
        pair, expires = _wait_for_pair(controller, root / "ready.json", identity)
        active = _live_layout(pair)
        prepared_display(pair)
        yield LiveDisplay((pair[0], pair[1]), trace, controller, expires)
    except BaseException as error:
        try:
            _retire(controller, root, trace, identity, runner_image, "aborted", active)
        except Exception as retirement_error:
            raise error from retirement_error
        raise
    else:
        _retire(controller, root, trace, identity, runner_image, "completed", active)
