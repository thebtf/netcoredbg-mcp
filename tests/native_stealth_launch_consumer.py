"""Observe a real stealth launch without sending keyboard or pointer input."""

import asyncio
import base64
import ctypes
import hashlib
import io
import json
import re
import time
from ctypes import wintypes
from pathlib import Path

import psutil
from PIL import Image

from .native_window_discovery_consumer import call, require
from .native_wpf_journey_consumer import window_observation

TRACE = "NATIVE_STEALTH_RESTORE "
MARKER = (36, 59, 225)
FRAME = (245, 245, 220)
FILETIME_EPOCH_TICKS = 504911232000000000
# Fixture UTC and the Python sampler round different Windows clocks.
CLOCK_TICK = 160_000
POST_RELEASE_SECONDS = 5
TOOLS = {
    "start_debug",
    "get_debug_state",
    "stop_debug",
    "ui_find_element",
    "ui_hover",
    "ui_take_screenshot",
}


def trace_rows(path):
    return [json.loads(line[len(TRACE) :]) for line in stderr_lines(path) if line.startswith(TRACE)]


def stderr_lines(path):
    return [
        line.decode("utf-8", errors="replace")
        for line in path.read_bytes().splitlines(keepends=True)
        if line.endswith(b"\n")
    ]


def wheel_restore_rows(path):
    return [
        match.groups()
        for line in stderr_lines(path)
        if (
            match := re.search(
                r"\[launch\] stealth foreground restore "
                r"(?:hwnd=(\d+) restored=(True|False)|skipped; foreground moved to pid=(\d+))",
                line,
            )
        )
    ]


def fixture_rows(directory):
    path = directory / "stealth-observations.jsonl"
    try:
        data = path.read_bytes()
    except (FileNotFoundError, PermissionError):
        return []
    return [json.loads(line) for line in data.splitlines(keepends=True) if line.endswith(b"\n")]


def signal(directory, name, text=None):
    path = directory / name
    if text is None:
        path.touch(exist_ok=False)
    else:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(text, encoding="ascii")
        tmp.replace(path)


async def await_value(read, description, timeout=8):
    deadline = time.monotonic() + timeout
    while True:
        value = read()
        if value is not None:
            return value
        if time.monotonic() >= deadline:
            raise ValueError(description)
        await asyncio.sleep(0.01)


async def await_stage(directory, stage, *, timeout=8, after=0):
    return await await_value(
        lambda: next(
            (r for r in fixture_rows(directory) if r["stage"] == stage and r["sequence"] > after),
            None,
        ),
        f"Hosted fixture {directory.name} did not publish {stage}",
        timeout,
    )


class ForegroundSamples:
    """Independent Win32 reads, checked against exact births of allowlisted fixture processes."""

    def __init__(self):
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.user.GetForegroundWindow.restype = wintypes.HWND
        self.user.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.DWORD),
        ]
        self.user.GetWindowThreadProcessId.restype = wintypes.DWORD
        self.user.IsWindowVisible.argtypes = [wintypes.HWND]
        self.user.IsWindowVisible.restype = wintypes.BOOL
        self.user.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
        self.user.GetCursorPos.restype = wintypes.BOOL
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.kernel.OpenProcess.restype = wintypes.HANDLE
        self.kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [
            ctypes.POINTER(wintypes.FILETIME)
        ] * 4
        self.kernel.GetProcessTimes.restype = wintypes.BOOL
        self.kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self.kernel.WaitForSingleObject.restype = wintypes.DWORD
        self.kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        self.kernel.GetExitCodeProcess.restype = wintypes.BOOL
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self.kernel.CloseHandle.restype = wintypes.BOOL
        self.handles = {}
        self.rows = []

    def track(self, ready, expected_pid):
        pid = ready["pid"]
        require(
            pid == expected_pid and pid not in self.handles, "fixture did not report its owned PID"
        )
        handle = self.kernel.OpenProcess(0x00101000, False, pid)
        require(handle, "could not retain fixture process birth")
        self.handles[pid] = handle
        require(
            self.birth(pid) == ready["birthUtcTicks"], "fixture reported a different process birth"
        )

    def birth(self, pid):
        handle = self.handles.get(pid)
        if handle is None or self.kernel.WaitForSingleObject(handle, 0) != 258:
            return None
        times = [wintypes.FILETIME() for _ in range(4)]
        require(
            self.kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)),
            "GetProcessTimes failed",
        )
        creation = times[0]
        return FILETIME_EPOCH_TICKS + (creation.dwHighDateTime << 32) + creation.dwLowDateTime

    def exit_code(self, pid):
        handle = self.handles[pid]
        outcome = self.kernel.WaitForSingleObject(handle, 0)
        if outcome == 258:
            return None
        code = wintypes.DWORD()
        require(
            outcome == 0 and self.kernel.GetExitCodeProcess(handle, ctypes.byref(code)),
            "could not read the retained fixture exit outcome",
        )
        return code.value

    def window(self, hwnd):
        pid = wintypes.DWORD()
        thread = self.user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)) if hwnd else 0
        return {
            "hwnd": hwnd,
            "pid": pid.value,
            "threadId": thread,
            "birthUtcTicks": self.birth(pid.value),
        }

    def take(self, stage=None):
        hwnd = self.user.GetForegroundWindow() or 0
        window = self.window(hwnd)
        cursor = wintypes.POINT()
        require(self.user.GetCursorPos(ctypes.byref(cursor)), "hosted input desktop is unavailable")
        row = {
            "monotonicNs": time.monotonic_ns(),
            "utcTicks": time.time_ns() // 100 + 621355968000000000,
            "window": window,
            "cursor": [cursor.x, cursor.y],
            "stage": stage,
            "stable": (self.user.GetForegroundWindow() or 0) == hwnd,
        }
        self.rows.append(row)
        return row

    async def watch(self):
        while True:
            self.take()
            await asyncio.sleep(0.005)

    def close(self):
        for handle in self.handles.values():
            self.kernel.CloseHandle(handle)


class TimedWire:
    def __init__(self, wire):
        self.wire = wire

    @property
    def next_id(self):
        return self.wire.next_id

    async def begin(self, method, params):
        start = time.monotonic_ns()
        key = await self.wire.begin(method, params)
        self.wire.frames[-1]["monotonicNs"] = start
        return key

    async def response(self, key):
        start = len(self.wire.frames)
        result = await self.wire.response(key)
        for frame in self.wire.frames[start:]:
            frame.setdefault("monotonicNs", time.monotonic_ns())
        return result

    async def raw_tool(self, name, args):
        key = await self.begin("tools/call", {"name": name, "arguments": args})
        message = await self.response(key)
        require("result" in message, f"{name} returned an RPC error: {message}")
        return key, message["result"]


def matches(row, window):
    return row["stable"] is True and row["window"] == window


def require_path(rows, start, windows):
    """Select a real ordered transition, never infer one from endpoints or a reply."""
    proved = []
    for row in rows[start:]:
        if not row["stable"] or not row["window"]["hwnd"]:
            continue
        require(row["window"] in windows, "an unrelated foreground owner interrupted the witness")
        if proved and matches(row, windows[len(proved) - 1]):
            continue
        require(matches(row, windows[len(proved)]), "foreground transition was out of order")
        proved.append(row)
        if len(proved) == len(windows):
            return proved
    raise ValueError("No independent original → target → exact original foreground transition")


def require_settled_restore(rows, start, original, target, released_ticks):
    path = [rows[start]]
    last_transition = start
    cursor = rows[start]["cursor"]
    for index in range(start + 1, len(rows)):
        row = rows[index]
        require(row["cursor"] == cursor, "pointer moved during stealth startup")
        if not row["stable"] or not row["window"]["hwnd"]:
            continue
        window = row["window"]
        require(window in (original, target), "an unrelated foreground owner interrupted stealth startup")
        if window == path[-1]["window"]:
            continue
        if window == target and len(path) > 1:
            require(row["utcTicks"] <= released_ticks + CLOCK_TICK,
                    "the launch target regained foreground after startup")
        path.append(row)
        last_transition = index
    require(len(path) >= 3 and path[-1]["window"] == original,
            "the original did not retain foreground after restoration")
    require_quiet(rows, last_transition, original)
    return path


def require_restore(row, request, reason, destination, foreground, target):
    require(
        str(row["requestId"]) == str(request)
        and isinstance(row["sessionId"], str)
        and row["sessionId"],
        "restore record is not bound to this start request",
    )
    require(
        row["reason"] == reason
        and type(row["dispatches"]) is int
        and (1 <= row["dispatches"] <= 7 if reason == "restored" else row["dispatches"] == 0),
        f"unexpected restore decision or dispatch count: {row}",
    )
    require(
        row["destination"] == destination and row["foreground"] == foreground,
        "restore decision did not sample the independently witnessed windows",
    )
    require(
        row["targetPid"] == target["pid"]
        and isinstance(row["targetIdentity"], str)
        and row["targetIdentity"] == f"process_{target['pid']}_start_{target['birthUtcTicks']}",
        "restore decision did not bind the admitted DAP launch birth",
    )


def require_quiet(rows, start, window):
    bracket = rows[start:]
    require(
        len(bracket) >= 2
        and all(matches(r, window) and r["cursor"] == bracket[0]["cursor"] for r in bracket),
        "foreground or pointer moved during a non-activating operation",
    )
    return [bracket[0], bracket[-1]]


def hover_refusal(result):
    message = result.error or ""
    return "stealth mode" in message.lower() and "ui_bring_to_front" in message


def png_result(result, target, *, candidate, expected_size, workspace=None, retained=None,
               archived_inline=False):
    require(not result.get("isError"), "screenshot returned an MCP error")
    blocks = result.get("content", [])
    images = [block for block in blocks if block.get("type") == "image"]
    texts = [json.loads(block["text"]) for block in blocks if block.get("type") == "text"]
    if not images:
        detail = json.dumps([result.get("structuredContent"), texts]).lower()
        if "probable" in detail and "black" in detail and "ui_bring_to_front" in detail:
            return {"status": "unusable-probable-black"}
        require(
            candidate
            and "no usable nonactivating png is available for the originally observed window"
            in detail
            and "ui_bring_to_front" in detail,
            f"PNG was missing without a bounded capture refusal: {detail}",
        )
        return {"status": "unusable-nonactivating-capture"}
    mime = "image/png" if archived_inline else "image/webp"
    require(
        len(images) == len(texts) == 1 and images[0].get("mimeType") == mime,
        f"invalid image payload; expected {mime}",
    )
    pixels = base64.b64decode(images[0]["data"], validate=True)
    metadata = texts[0]
    preview_digest = None
    if not archived_inline:
        require(
            workspace is not None and retained is not None
            and metadata.get("format") == "png" and isinstance(metadata.get("hd_path"), str),
            "missing HD PNG provenance",
        )
        path = Path(metadata["hd_path"])
        pattern = r"[A-Za-z0-9_-]{43}\.png" if candidate else r"screenshot_[0-9a-f]{8}\.png"
        require(path.is_absolute() and re.fullmatch(pattern, path.name), "invalid HD PNG path")
        path = path.resolve(strict=True)
        private = workspace / "artifacts" if candidate else workspace
        require(path.is_relative_to(private.resolve(strict=True)) and path.is_file(),
                "HD PNG is outside this peer's private workspace")
        preview_digest = verify_webp_marker(pixels, expected_size)
        with path.open("rb") as stream:
            pixels = stream.read(16 * 1024 * 1024 + 1)
        require(len(pixels) <= 16 * 1024 * 1024, "HD PNG exceeded the expected byte limit")
    digest = verify_png_marker(pixels, expected_size)
    if candidate:
        verify_png_provenance(metadata, target, digest, preview_digest, expected_size)
    proof = {"status": "marker-decoded", "sha256": digest}
    if preview_digest is not None:
        assert retained is not None
        with retained.open("xb") as stream:
            stream.write(pixels)
        proof.update(previewMime=mime, previewSha256=preview_digest, hdArtifact=retained.name)
    return proof


def verify_png_provenance(metadata, target, digest, preview_digest, expected_size):
    require(
        metadata.get("process_id") == target["pid"] and metadata.get("hwnd") == target["hwnd"]
        and metadata.get("sha256") == digest,
        "PNG did not bind the admitted window and original bytes",
    )
    if preview_digest is not None:
        require(metadata.get("preview_sha256") == preview_digest
                and (metadata.get("width"), metadata.get("height")) == expected_size
                and metadata.get("preview_width") == expected_size[0],
                "Preview metadata did not bind the original bytes and geometry")


def verify_webp_marker(pixels, expected_size):
    with Image.open(io.BytesIO(pixels)) as preview:
        require(preview.format == "WEBP" and preview.size == expected_size,
                "WebP preview has the wrong decoded format or dimensions")
        center = preview.convert("RGB").getpixel((preview.width // 2, preview.height // 2))
        require(max(abs(actual - expected) for actual, expected in zip(center, MARKER)) <= 20,
                "WebP preview does not show the original marker")
    return hashlib.sha256(pixels).hexdigest()


def verify_png_marker(pixels, expected_size):
    with Image.open(io.BytesIO(pixels)) as image:
        require(
            image.format == "PNG"
            and image.size == expected_size
            and 0 < image.width <= 1568
            and 0 < image.height <= 1568,
            "invalid PNG bounds",
        )
        rgb = image.convert("RGB")
        width, height = image.size
        histogram = {color: count for count, color in rgb.getcolors(width * height) or []}
        require(
            rgb.getpixel((width // 2, height // 2)) == MARKER
            and histogram.get(MARKER, 0) > width * height // 8
            and histogram.get(FRAME, 0) > width * height // 8,
            "PNG did not contain the live WPF debuggee marker and its frame",
        )
    return hashlib.sha256(pixels).hexdigest()


def state_pid(state):
    fields = (state.body, state.envelope)
    pid = next(
        (
            value
            for data in fields
            for key in ("debuggeePid", "processId", "process_id")
            if type(value := data.get(key)) is int and value > 0
        ),
        None,
    )
    require(
        state.error is None and pid is not None,
        "public debug state did not expose the DAP launch PID",
    )
    return pid


async def sample_fixture(directory):
    previous = fixture_rows(directory)[-1]["sequence"]
    signal(directory, "stealth.sample")
    return await await_stage(directory, "sample", after=previous)


def require_no_input(rows):
    require(
        rows and all(r["keys"] == 0 and r["pointerButtons"] == 0 for r in rows),
        "fixture received keyboard or pointer-button input",
    )


async def positive_tools(wire, samples, original_dir, original, target, candidate, workspace, hd, *, settled):
    selector = {"automation_id": "HostedStealthWitness"}
    pointer = {"automation_id": "HostedStealthAbsentHoverControl"}
    samples.take("before-stealth-hover")
    hover = await call(wire, "ui_hover", pointer)
    require(hover_refusal(hover), f"hover did not return the stealth refusal: {hover.envelope}")
    samples.take("after-stealth-hover")
    require_quiet(samples.rows, settled, original)

    start = len(samples.rows)
    samples.take("before-png")
    found = await call(wire, "ui_find_element", selector)
    require(
        found.error is None and found.body.get("found") is True,
        f"could not pin target selector: {found.envelope}",
    )
    size, covered = window_observation(target["hwnd"], original["hwnd"])
    require(covered, "original fixture did not cover the debuggee marker before capture")
    screenshot_id, result = await wire.raw_tool(
        "ui_take_screenshot", {"format": "png", "max_width": 1568}
    )
    samples.take("after-png")
    require(
        window_observation(target["hwnd"], original["hwnd"]) == (size, True),
        "debuggee geometry or covering fixture changed during capture",
    )
    png = png_result(
        result, target, candidate=candidate, expected_size=size, workspace=workspace, retained=hd
    )
    png_bracket = require_quiet(samples.rows, start, original)
    facts = {
        "hoverRequest": hover.request["id"],
        "pngRequest": screenshot_id,
        "png": png,
        "pngBracket": png_bracket,
        "coveredTargetSize": size,
    }
    if not candidate:
        require_quiet(samples.rows, settled, original)
        return facts

    signal(original_dir, "foreground-guard.begin")
    try:
        guard = await sample_fixture(original_dir)
        require(
            guard["guard"]["state"] == "locked" and guard["foregroundHwnd"] == original["hwnd"],
            "the original owned window could not establish the OS activation denial control",
        )
        samples.take("before-guarded-denial")
        denied = await call(wire, "ui_bring_to_front", {})
        require(
            denied.error is None
            and denied.body.get("activated") is False
            and denied.body.get("stealth_mode") is True
            and denied.body.get("activation_attempted") is True
            and denied.body.get("activation_api_result") is False
            and denied.body.get("hwnd") == target["hwnd"],
            f"owned OS denial not observed: {denied.envelope}",
        )
        still_blocked = await call(wire, "ui_hover", pointer)
        require(hover_refusal(still_blocked), "denied foreground request ended stealth")
        after = await sample_fixture(original_dir)
        require(
            after["guard"]["state"] == "locked"
            and after["guard"]["keyboardHwnd"] == guard["guard"]["keyboardHwnd"],
            "original fixture did not retain keyboard focus while locked",
        )
        samples.take("after-guarded-denial")
        require_quiet(samples.rows, settled, original)
    finally:
        signal(original_dir, "foreground-guard.end")
        released = await sample_fixture(original_dir)
        require(
            released["guard"]["state"] == "released", "original fixture failed to release its lock"
        )

    before = samples.take("before-explicit-activation")
    require_quiet(samples.rows, settled, original)
    activated = await call(wire, "ui_bring_to_front", {})
    after = samples.take("after-explicit-activation")
    require(
        activated.error is None
        and activated.body.get("activated") is True
        and activated.body.get("stealth_mode") is False
        and activated.body.get("hwnd") == target["hwnd"]
        and matches(after, target),
        f"explicit activation did not reach the same owned target: {activated.envelope}",
    )
    later = await call(wire, "ui_hover", pointer)
    require(
        later.error is None and later.body.get("status") == "BLOCKED"
        and later.body.get("pointerMutationState") == "not_started"
        and "selector did not resolve" in later.body.get("reason", ""),
        f"expected an ordinary missing-selector refusal after leaving stealth: {later.envelope}",
    )
    facts.update(
        denialRequest=denied.request["id"],
        retainedStealthRequest=still_blocked.request["id"],
        activationRequest=activated.request["id"],
        activationBracket=[before, after],
        postStealthHoverRequest=later.request["id"],
    )
    return facts


async def launch(
    wire,
    samples,
    directories,
    fixture,
    peer,
    peer_seen,
    original,
    foreign_ready,
    *,
    candidate,
    case,
    env,
    stderr,
    hd,
):
    target_dir = directories["target"]
    start = len(samples.rows)
    require(
        matches(samples.take("before-launch"), original),
        "the exact original window never acquired the hosted foreground",
    )
    started = await call(
        wire,
        "start_debug",
        {
            "program": str(fixture),
            "cwd": str(fixture.parent),
            "env": env(target_dir, "target"),
            "pre_build": False,
            "stop_at_entry": False,
            "stealth_mode": True,
        },
    )
    require(
        started.error is None and started.body.get("success") is True,
        f"public stealth launch refused: {started.envelope}",
    )
    request = started.request["id"]
    published = time.monotonic()
    required_launch_prefix = samples.take("after-launch-reply")
    require(
        matches(required_launch_prefix, original),
        "foreground changed while the fixture head was still gated",
    )
    ready = await await_stage(target_dir, "ready", timeout=4)
    require(not ready["visible"] and ready["hwnd"] == 0, "debuggee head was not gated")
    target_proc = psutil.Process(ready["pid"])
    require(
        target_proc in psutil.Process(peer.pid).children(recursive=True),
        "debuggee was not launched by the installed peer",
    )
    peer_seen.add(target_proc)
    samples.track(ready, target_proc.pid)
    restore = None
    foreign = replacement = retired = None
    release_index = len(samples.rows)
    if case == "foreign":
        signal(directories["foreign"], "stealth.release")
        shown = await await_stage(directories["foreign"], "released", timeout=3)
        foreign = samples.window(shown["hwnd"])
        require(
            foreign["pid"] == foreign_ready["pid"]
            and foreign["pid"] not in (original["pid"], target_proc.pid)
            and matches(samples.take("foreign-became-foreground"), foreign),
            "a separate foreign fixture was not foreground during the restore window",
        )
        if candidate:
            restore = await await_value(
                lambda: next(iter(trace_rows(stderr)), None), "no terminal foreign decision"
            )
        else:
            await await_value(
                lambda: next(iter(wheel_restore_rows(stderr)), None),
                "frozen wheel did not observe the separate foreign foreground owner",
            )
            require(
                wheel_restore_rows(stderr) == [(None, None, str(foreign["pid"]))],
                "frozen wheel did not reject the independently sampled foreign owner",
            )
        require(
            matches(samples.take("foreign-before-target-release"), foreign),
            "foreign fixture did not retain foreground",
        )
    if case == "destination":
        signal(directories["original"], "stealth.retire", str(target_proc.pid))
        staged = await await_stage(directories["original"], "replacement-staged", timeout=2)
        replacement = samples.window(staged["hwnd"])
        require(
            replacement["hwnd"] != original["hwnd"]
            and replacement["pid"] == original["pid"]
            and replacement["birthUtcTicks"] == original["birthUtcTicks"],
            "replacement reused the original capability",
        )
        require(
            matches(samples.take("replacement-staged-without-activation"), original),
            "replacement stole foreground before launch",
        )
    release = samples.take("release-held-debuggee")
    signal(target_dir, "stealth.release")
    shown = await await_stage(target_dir, "released", timeout=5)
    target = samples.window(shown["hwnd"])
    require(
        target["pid"] == target_proc.pid
        and target["birthUtcTicks"] == ready["birthUtcTicks"]
        and shown["visible"]
        and samples.user.IsWindowVisible(target["hwnd"]),
        "debugger could not create a visible same-birth WPF head",
    )
    if candidate and restore is None:
        restore = await await_value(
            lambda: next(iter(trace_rows(stderr)), None), "no terminal restore decision"
        )
    if case == "destination":
        retired = await await_stage(directories["original"], "retired", timeout=3)
        assert replacement is not None
        require(
            retired["retiredHwnd"] == original["hwnd"]
            and retired["hwnd"] == replacement["hwnd"]
            and retired["foregroundHwnd"] == target["hwnd"]
            and retired["foregroundPid"] == target["pid"]
            and samples.window(original["hwnd"])["threadId"] == 0,
            "the exact original HWND did not retire with the admitted debuggee foreground",
        )
    shown_at = time.monotonic()
    settle_at = max(published + 5.6, release["monotonicNs"] / 1_000_000_000 + POST_RELEASE_SECONDS,
                    shown_at + (5.6 if case == "foreign" else 0.8))
    await asyncio.sleep(max(0, settle_at - time.monotonic()))
    state = await call(wire, "get_debug_state", {})
    require(state_pid(state) == target["pid"], "public DAP state names a different debuggee")
    settled = len(samples.rows)
    samples.take("after-restore-window")
    if case == "positive":
        path = require_settled_restore(samples.rows, start, original, target, shown["utcTicks"])[:3]
        if candidate:
            require_restore(restore, request, "restored", original, target, target)
        else:
            require(
                (str(original["hwnd"]), "True", None) in wheel_restore_rows(stderr),
                "frozen wheel did not report restoring the witnessed original HWND",
            )
        evidence = await positive_tools(
            wire,
            samples,
            directories["original"],
            original,
            target,
            candidate,
            target_dir.parent,
            hd,
            settled=settled,
        )
    else:
        ending = samples.rows[release_index:]
        require(
            ending and matches(ending[-1], target),
            "the debuggee did not take and retain foreground in the negative control",
        )
        first_target = next((n for n, row in enumerate(ending) if matches(row, target)), None)
        require(first_target is not None, "no independent sample of target foreground")
        require(
            all(matches(row, target) for row in ending[first_target:]),
            "a late or unrelated foreground switch followed the debuggee",
        )
        if case == "foreign":
            assert foreign is not None
            require_path(samples.rows, start, [original, foreign, target])
            if candidate:
                require_restore(restore, request, "foreign_foreground", original, foreign, target)
            evidence = {"foreign": foreign}
        else:
            assert retired is not None and replacement is not None
            require_path(samples.rows, start, [original, target])
            if candidate:
                require_restore(restore, request, "destination_changed", original, target, target)
            original_log = fixture_rows(directories["original"])
            require(
                not any(
                    r["stage"] == "activated" and r["hwnd"] == replacement["hwnd"]
                    for r in original_log
                ),
                "replacement window received a WPF activation event",
            )
            evidence = {"retirement": retired, "replacement": replacement}
        path = [samples.rows[start], ending[first_target], ending[-1]]
    if candidate:
        require(
            trace_rows(stderr) == [restore], "duplicate or unowned foreground restoration record"
        )
    else:
        evidence["wheelRestoreLog"] = wheel_restore_rows(stderr)
        if case == "foreign":
            assert foreign is not None
            require(
                evidence["wheelRestoreLog"] == [(None, None, str(foreign["pid"]))],
                "frozen wheel resumed after foreign refusal",
            )
    for directory in directories.values():
        await sample_fixture(directory)
        require_no_input(fixture_rows(directory))
    signal(target_dir, "stealth.exit")
    final_target = await await_stage(target_dir, "exit")
    require_no_input([final_target])
    target_exit = await await_value(
        lambda: samples.exit_code(target["pid"]), "owned debuggee did not exit naturally"
    )
    require(target_exit == 0, f"owned debuggee exited with status {target_exit}")
    stop = await call(wire, "stop_debug", {})
    require(stop.error is None, f"public stop failed: {stop.envelope}")
    if candidate:
        require(not any((target_dir.parent / "artifacts").rglob("*")),
                "native screenshot files survived session stop")
    return {
        "launchRequest": request,
        "stateRequest": state.request["id"],
        "stopRequest": stop.request["id"],
        "original": original,
        "target": target,
        "targetExitCode": target_exit,
        "path": path,
        "restore": restore,
        **evidence,
    }
