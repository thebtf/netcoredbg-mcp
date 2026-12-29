"""Exercise the packaged compatibility tools against covered, test-owned WPF windows."""

from __future__ import annotations

import argparse
import asyncio
import base64
import ctypes
import hashlib
import io
import json
import math
import os
import shutil
import subprocess
from ctypes import wintypes
from pathlib import Path

import psutil
from PIL import Image

from tests.installed_reference_consumer import PROTOCOL, Wire, require
from tests.native_physical_click_consumer import DesktopWitness, foreground_observer, require_delivery, require_no_delivery
from tests.native_target_binding_consumer import (
    ACTION,
    bundle_processes,
    digest,
    observation,
    require_runner,
    unbound_witness,
)
from tests.window_capture_observer import (
    CALIBRATION_RGB,
    _enable_per_monitor_dpi_coordinates,
    _foreground_hwnd,
    _physical_window_for_process,
    _repaint_compositor_marker,
)

INITIAL = (36, 59, 225)
INVOKED = (26, 196, 86)
COVER = (221, 40, 156)
FRAME = (243, 226, 193)
IGNORED_SCREENSHOT_DEFAULT_WIDTH = 173
ADMISSION_QUALITY = 42


async def drain_owned_raster_peer(host, seen, watched):
    async def drain():
        host.stdin.close()
        try:
            async with asyncio.timeout(20):
                tail = await host.stdout.read()
                await host.wait()
        except TimeoutError:
            if host.returncode is None:
                try:
                    host.kill()
                except ProcessLookupError:
                    pass
            async with asyncio.timeout(10):
                await host.wait()
            raise
        finally:
            _, alive = await asyncio.to_thread(psutil.wait_procs, list(seen), timeout=10)
            require(not alive and not bundle_processes(watched), "owned raster processes survived peer retirement")
        require(host.returncode == 0 and not tail, "installed raster peer did not drain naturally")
        return tail, alive

    cleanup = asyncio.create_task(drain())
    cancellation = None
    while True:
        try:
            result = await asyncio.shield(cleanup)
            break
        except asyncio.CancelledError as error:
            if cleanup.cancelled():
                raise
            cancellation = error
        except Exception as error:
            if cancellation is not None:
                raise cancellation from error
            raise
    if cancellation is not None:
        raise cancellation
    return result


async def tool_call(wire: Wire, tool: str, **args) -> dict:
    return await wire.request("tools/call", {"name": tool, "arguments": args})


def envelope(result: dict, *, refused: bool = False) -> dict:
    require(not result.get("isError"), f"unexpected MCP error: {result.get('content')}")
    require(
        all(block["type"] == "text" for block in result["content"]),
        "unexpected pixels in non-image result",
    )
    (block,) = result["content"]
    body = json.loads(block["text"])
    require(isinstance(body, dict) and result.get("structuredContent", body) == body,
            "invalid or conflicting WPF tool response")
    require(bool(body.get("error")) == refused and (not refused or "data" not in body), str(body))
    return body


def verify_pixels(data, encoding, size, marker):
    with Image.open(io.BytesIO(data)) as image:
        require(image.format == encoding and image.size == size, f"wrong decoded {encoding} raster")
        rgb = image.convert("RGB")
        tolerance = 0 if encoding == "PNG" else 20

        def close(actual, expected):
            return max(abs(a - b) for a, b in zip(actual, expected)) <= tolerance

        center = rgb.getpixel((rgb.width // 2, rgb.height // 2))
        require(close(center, marker), f"wrong visual state at center: {center}; expected {marker}")
        require(
            all(close(rgb.getpixel(p), FRAME) for p in
                [(rgb.width // 2, rgb.height // 16), (rgb.width // 32, rgb.height // 2)]),
            "expected the window frame outside the colored marker",
        )
        if encoding == "PNG":
            histogram = {color: count for count, color in rgb.getcolors(rgb.width * rgb.height)}
            require(histogram.get(marker, 0) > rgb.width * rgb.height // 32, "missing exact PNG marker")
            require(histogram.get(COVER, 0) == 0, "covering window leaked into the screenshot")


def retained_raster(path, artifact_root, encoding):
    path = Path(path)
    require(path.is_absolute(), "invalid retained file path")
    root = Path(artifact_root)
    # Use the same namespace for strict resolution and containment, but preserve inventory path identity.
    if os.name == "nt":
        def extended(local):
            if local.is_absolute() and len(local.drive) == 2 and local.drive.endswith(":"):
                return Path("\\\\?\\" + str(local))
            return local

        path = extended(path)
        root = extended(root)
    require(not path.is_symlink(), "invalid retained file path")
    path = path.resolve(strict=True)
    require(path.is_relative_to(root) and path.suffix == "." + encoding.lower(),
            "file is not retained in the session's artifact root in the requested format")
    return Path(artifact_root) / path.relative_to(root), path.read_bytes()


def verify_preview(result, report, marker, size, max_width, grade):
    require(not result.get("isError"), "screenshot returned a tool error")
    blocks = result["content"]
    if [block["type"] for block in blocks] != ["image", "text"]:
        raise ValueError(f"missing image/metadata: {result.get('structuredContent')}")
    require(blocks[0]["mimeType"] == "image/webp", "wrong inline MIME type")
    meta = json.loads(blocks[1]["text"])
    inline = base64.b64decode(blocks[0]["data"], validate=True)
    width = min(size[0], max_width)
    dimensions = (width, max(1, size[1] * width // size[0]))
    require(
        meta["preview_sha256"] == hashlib.sha256(inline).hexdigest()
        and meta["process_id"] == report["pid"]
        and meta["hwnd"] == int(report["hwnd"])
        and meta["evidence_grade"] == grade
        and (meta["width"], meta["height"]) == dimensions
        and meta["preview_width"] == width,
        "metadata does not describe this fixture window and its preview",
    )
    verify_pixels(inline, "WEBP", dimensions, marker)
    return meta, inline, dimensions


def verify_screenshot(result, report, marker, size, artifact_root, encoding, max_width=1568, *, retain_to=None,
                      distinct_hd=False, grade="preview_only"):
    meta, inline, dimensions = verify_preview(result, report, marker, size, max_width, grade)
    path, hd = retained_raster(meta["hd_path"], artifact_root, encoding)
    sha = hashlib.sha256(hd).hexdigest()
    require(meta["sha256"] == sha and meta["format"] == encoding.lower(), "HD metadata differs from the file")
    if distinct_hd:
        require(hd != inline, "configured HD quality reused the independent inline preview")
    if retain_to is not None:
        retain_to.write_bytes(hd)
    verify_pixels(hd, encoding, dimensions, marker)
    return sha, path


def verify_target_comparison(meta, report, size, expected_size):
    hwnd = int(report["hwnd"])
    differing = [field for field, actual, expected in zip(("width", "height"), size, expected_size) if actual != expected]
    receipt = {
        "expected": dict(hwnd=hwnd, width=expected_size[0], height=expected_size[1],
                         unit="physical_px", coordinate_space="raw_raster"),
        "actual": dict(hwnd=hwnd, width=size[0], height=size[1], unit="physical_px",
                       coordinate_space="window", bounds_source="GetWindowRect"),
        "mismatch_fields": differing,
    }
    status = "mismatch" if differing else "matched"
    if differing:
        receipt["code"] = "PHYSICAL_CAPTURE_MISMATCH"
    require(meta["physical_target"] == dict(receipt, status=status)
            and meta["target_comparability"] == dict(receipt, status=status.upper()),
            "strict receipts do not describe the asserted and independently observed physical dimensions")
    if differing:
        require(not any(key.startswith(("hd_", "raw_", "crop_")) or key in {"sha256", "retention", "capture_metadata"}
                        for key in meta), "size-only mismatch returned retained evidence metadata")
    else:
        require(meta["capture_metadata"]["raw_raster"] == dict(width=size[0], height=size[1], unit="physical_px",
                                                               coordinate_space="window", raster_source="PrintWindow",
                                                               bounds_source="GetWindowRect"),
                "strict raw raster metadata does not describe the observed window")


def verify_lossless_evidence(result, report, geometry, artifact_root, rect, *, strict=False):
    meta = json.loads(result["content"][1]["text"])
    bounds, client, dpi = geometry
    size = (bounds["right"] - bounds["left"], bounds["bottom"] - bounds["top"])
    capture = meta["capture_metadata"]
    scale = dpi / 96
    require(
        meta["method"] == capture["method"] == "PrintWindow"
        and meta["flags"] == 2
        and meta["window_bounds"] == bounds
        and meta["client_rect"] == capture["client_rect"] == client
        and meta["dpi"] == capture["dpi"] == dpi
        and capture["dpi_scale"] == scale
        and capture["hwnd"] == int(report["hwnd"])
        and (capture["logical_width"], capture["logical_height"]) == (size[0] / scale, size[1] / scale)
        and (capture["physical_width"], capture["physical_height"]) == size
        and (meta["raw_width"], meta["raw_height"]) == size
        and meta["raw_mime"] == "image/png"
        and meta["retention"] == "stop_cleanup_or_stale_gc_after_4h",
        "raw provenance differs from the independent physical window geometry",
    )
    if strict:
        verify_target_comparison(meta, report, size, size)
    else:
        require(meta["target_comparability"] == {"status": "UNASSERTED"}, "unasserted evidence claimed target comparison")
    raw_path, raw = retained_raster(meta["raw_path"], artifact_root, "PNG")
    require(hashlib.sha256(raw).hexdigest() == meta["raw_sha256"], "raw PNG digest mismatch")
    verify_pixels(raw, "PNG", size, INITIAL)
    if rect is None:
        require(not any(key.startswith("crop_") for key in meta), "unrequested crop was published")
        return raw_path, None

    x, y, width, height = rect
    require(meta["crop_rect"] == dict(x=x, y=y, width=width, height=height)
            and (meta["crop_width"], meta["crop_height"]) == (width, height), "wrong physical crop metadata")
    crop_path, crop = retained_raster(meta["crop_path"], artifact_root, "PNG")
    require(hashlib.sha256(crop).hexdigest() == meta["crop_sha256"], "crop PNG digest mismatch")
    with Image.open(io.BytesIO(raw)) as original, Image.open(io.BytesIO(crop)) as cropped:
        require(cropped.format == "PNG" and cropped.size == (width, height), "wrong decoded crop dimensions or codec")
        expected = original.crop((x, y, x + width, y + height)).convert("RGBA")
        colors = {color[:3] for _, color in expected.getcolors(width * height)}
        require({INITIAL, FRAME} <= colors,
                "physical crop did not cross the fixture's frame/marker edge")
        require(cropped.convert("RGBA").tobytes() == expected.tobytes(), "crop differs from the original PNG pixels")
    return raw_path, crop_path


def window_observation(target: int, cover: int) -> tuple[tuple[int, int], bool]:
    box, covered, _ = _observe_window(target, cover)
    return (box.right - box.left, box.bottom - box.top), covered


def window_geometry(target: int, cover: int):
    client = wintypes.RECT()
    box, covered, dpi = _observe_window(target, cover, client)

    def rect_dict(rect):
        return {field: getattr(rect, field) for field in ("left", "top", "right", "bottom")}

    return (rect_dict(box), rect_dict(client), dpi), covered


def _observe_window(target: int, cover: int, client: wintypes.RECT | None = None):
    api = ctypes.WinDLL("user32", use_last_error=True)
    api.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    api.WindowFromPoint.argtypes = [wintypes.POINT]
    api.WindowFromPoint.restype = wintypes.HWND
    api.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    api.GetAncestor.restype = wintypes.HWND
    api.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    api.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
    previous = api.SetThreadDpiAwarenessContext(
        -4
    )  # PER_MONITOR_AWARE_V2: measure physical pixels.
    require(bool(previous), "could not measure physical window geometry")
    try:
        box = wintypes.RECT()
        require(bool(api.GetWindowRect(target, ctypes.byref(box))), "lost fixture HWND")
        center = wintypes.POINT((box.left + box.right) // 2, (box.top + box.bottom) // 2)
        covered = api.GetAncestor(api.WindowFromPoint(center), 2) == cover
        if client is None:
            return box, covered, 0

        api.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        api.GetDpiForWindow.argtypes = [wintypes.HWND]
        api.GetDpiForWindow.restype = wintypes.UINT
        dpi = api.GetDpiForWindow(target)
        require(dpi > 0 and api.GetClientRect(target, ctypes.byref(client)), "could not measure fixture client geometry")
        return box, covered, dpi
    finally:
        require(bool(api.SetThreadDpiAwarenessContext(previous)), "could not restore DPI context")


async def next_report(root: Path, condition) -> dict:
    async with asyncio.timeout(25):
        while True:
            report = await observation(root)
            if condition(report):
                return report
            await asyncio.sleep(0.08)


async def fixture_journey(
    wire: Wire, parent: psutil.Process, args: argparse.Namespace, root: Path, seen: set,
    captures: list[dict], *, prompt_linked=False,
) -> str:
    await wire.request(
        "initialize",
        {
            "protocolVersion": PROTOCOL,
            "clientInfo": {"name": "wpf-journey", "version": "1"},
            "capabilities": {},
        },
    )
    await wire.send(method="notifications/initialized", params={})
    tools, _, _ = await wire.catalog("tools/list", "tools", "name")
    require(
        {"ui_find_element", "ui_invoke", "ui_take_screenshot"} <= tools.keys()
        and "debugSessionId" not in tools["ui_invoke"]["inputSchema"]["properties"],
        "not the compatible catalog",
    )
    screenshot_schema = tools["ui_take_screenshot"]["inputSchema"]["properties"]
    require(screenshot_schema["format"]["default"] == "webp"
            and screenshot_schema["max_width"]["default"] == 1568,
            "the installed screenshot defaults differ from the ordinary tool contract")
    annotations = args.raster_annotations or args.raster_annotated_click
    if annotations:
        annotation_schema = tools["ui_take_annotated_screenshot"]["inputSchema"]["properties"]
        require({key: item["default"] for key, item in annotation_schema.items()}
                == dict(max_depth=3, interactive_only=True, max_width=1568, format="webp", compact=True),
                "wrong installed annotation schema")
    if args.raster_geometry:
        for field in ("expected_hwnd", "expected_physical_width", "expected_physical_height"):
            require(screenshot_schema[field]["type"] == ["integer", "null"] and screenshot_schema[field]["default"] is None,
                    f"{field} is not an optional nullable integer on the installed tool")
    if args.raster_bitblt_diagnostic:
        require("typed_bitblt_fallback" not in screenshot_schema, "typed fallback must not add a public flag")
        return await raster_bitblt_journey(wire, parent, args, root, seen, captures)
    if args.raster_compositor:
        require(screenshot_schema.get("compositor_fallback", {}).get("type") == "boolean"
                and screenshot_schema["compositor_fallback"]["default"] is False,
                "compositor fallback is not an opt-in boolean on the installed tool")
        return await raster_compositor_journey(wire, parent, args, root, seen, captures)
    app = root / "target"
    app.mkdir()
    started = envelope(
        await tool_call(
            wire,
            "start_debug",
            program=str(args.fixture),
            cwd=str(args.fixture.parent),
            env={"PROVIDER_ATTACH_ORACLE_DIR": str(app), "NATIVE_WPF_JOURNEY_ROLE": "target",
                 **({"NATIVE_WPF_JOURNEY_WIDE": "1"} if args.raster_evidence else {}),
                 **({"NATIVE_WPF_JOURNEY_ANNOTATIONS": "1"} if annotations else {}),
                 **({"NATIVE_WPF_JOURNEY_ANNOTATION_CLICK": "1"} if args.raster_annotated_click else {})},
            **({"stealth_mode": False} if args.raster_annotated_click else {}),
            pre_build=False,
            stop_at_entry=False,
        )
    )
    require(started["data"]["success"] is True, str(started))
    original = await observation(app)
    target = psutil.Process(original["pid"])
    children = parent.children(recursive=True)
    require(
        target in children
        and any(Path(p.exe()) == args.debugger for p in children if p.is_running()),
        "wrong launch owner",
    )
    seen.update(children)
    require(original["invokeCount"] == 0, "fixture did not start at zero")
    selector = {"automation_id": ACTION}
    if not (args.raster_admission or args.raster_evidence or args.raster_geometry or annotations):
        found = envelope(await tool_call(wire, "ui_find_element", **selector))["data"]
        require(
            found.get("found") is True
            and found["automationId"] == ACTION
            and found["controlType"] == "Button",
            str(found),
        )
    click_env = {"NATIVE_WPF_JOURNEY_ANNOTATION_CLICK": "1"} if args.raster_annotated_click else None
    async with unbound_witness(args.fixture, root / "cover", role="cover", env=click_env) as other:
        require(
            other["pid"] != target.pid and other["hwnd"] != original["hwnd"],
            "cover is not independent",
        )

        def measured(report):
            return window_observation(int(report["hwnd"]), int(other["hwnd"]))

        if args.raster_evidence:
            geometry, covered = window_geometry(int(original["hwnd"]), int(other["hwnd"]))
            measured_size, _ = measured(original)
            captures.append({"stage": "wide-fixture", "window": original, "cover": other, "geometry": geometry,
                             "windowSize": measured_size, "covered": covered})
            require(1568 < measured_size[0] <= 4096,
                    f"owned fixture did not reach the default-width sentinel: {measured_size}")

        async with asyncio.timeout(8):
            while not measured(original)[1]:
                await asyncio.sleep(0.1)

        artifacts = root / "artifacts"

        async def capture(label, report, marker, measured_size, encoding, limit, *, distinct_hd=False, **kwargs):
            name = f"{label}.{encoding.lower()}"
            request_id = wire.next_id
            before = measured(report)
            observed = {"requestId": request_id, "file": name, "window": report, "cover": other,
                        "windowSize": before[0], "covered": before[1]}
            captures.append(observed)
            require(before == (measured_size, True), "window state changed before screenshot")
            result = await tool_call(wire, "ui_take_screenshot", **kwargs)
            retain_to = args.evidence / name if args.evidence is not None else None
            digest, path = verify_screenshot(result, report, marker, measured_size, artifacts, encoding, limit,
                                             retain_to=retain_to, distinct_hd=distinct_hd)
            require(measured(report) == before, "window state changed during screenshot")
            observed["sha256"] = digest
            return digest, path
        size, occluded = measured(original)
        if args.evidence is not None:
            captures.append({"stage": "initial", "window": original, "cover": other,
                             "windowSize": size, "covered": occluded})
        require(occluded and 320 < size[0] <= 4096, f"covered fixture cannot exercise reduced width: {size}, {occluded}")
        if args.raster_admission:
            return await raster_admission_journey(wire, app, original, target, artifacts, capture, measured, captures)
        if args.raster_evidence:
            return await raster_evidence_journey(wire, original, other, target, artifacts, size, args.evidence, captures)
        if args.raster_geometry:
            return await raster_geometry_journey(wire, original, other, target, artifacts, size, args.evidence, captures)
        if args.raster_annotated_click:
            return await raster_annotated_click_journey(wire, app, root / "cover", original, other, target, artifacts,
                                                        args.evidence, captures, prompt_linked=prompt_linked)
        if args.raster_annotations:
            return await raster_annotations_journey(wire, app, original, other, target, artifacts, args.evidence, captures)
        raster_digests = {}
        cases = [("default", {}, "WEBP", 1568), ("narrow", {"format": "webp", "max_width": 113}, "WEBP", 113),
                 ("jpeg", {"format": "jpeg", "max_width": 320}, "JPEG", 320),
                 ("png", {"format": "png", "max_width": 4096}, "PNG", 4096)]
        for label, settings, encoding, max_width in cases:
            before, path = await capture(label, original, INITIAL, size, encoding, max_width, **settings)
            require(path not in raster_digests, "two distinct captures reused an HD file")
            raster_digests[path] = before
        invoked = envelope(await tool_call(wire, "ui_invoke", **selector))["data"]
        require(
            invoked.get("invoked") is True and invoked.get("method") == "InvokePattern",
            str(invoked),
        )
        changed = await next_report(
            app, lambda r: r["invokeCount"] == 1 and r["sequence"] > original["sequence"]
        )
        require(
            changed["hwnd"] == original["hwnd"] and changed["pid"] == target.pid,
            "wrong action target",
        )
        await observation(app, changed["sequence"] + 1)
        image_sha, path = await capture("post-invoke", changed, INVOKED, size, "PNG", 4096,
                                        format="png", max_width=4096)
        require(path not in raster_digests, "post-invoke capture reused an HD file")
        raster_digests[path] = image_sha
        require(
            before != image_sha and measured(changed) == (size, True),
            "target not covered across capture",
        )
        (app / "replace.request").touch()
        replacement = await next_report(app, lambda r: r["hwnd"] != original["hwnd"])
        require(
            replacement["pid"] == target.pid
            and replacement["processStartTicks"] == original["processStartTicks"]
            and target.is_running(),
            "did not replace a window in the original live process",
        )
        stale = envelope(await tool_call(wire, "ui_invoke", **selector), refused=True)
        require("changed" in stale["error"].lower(), f"expected stale-window refusal: {stale}")
        inventory = set(artifacts.rglob("*"))
        envelope(await tool_call(wire, "ui_take_screenshot"), refused=True)
        require(set(artifacts.rglob("*")) == inventory, "stale screenshot retained a new file")
        watermark = await observation(app)
        fresh = await observation(app, watermark["sequence"] + 1)
        require(
            fresh["hwnd"] == replacement["hwnd"]
            and fresh["invokeCount"] == replacement["invokeCount"],
            "stale invocation changed replacement window",
        )
        envelope(await tool_call(wire, "ui_find_element", **selector), refused=True)
        title = "Provider attach fixture"
        switched = envelope(await tool_call(wire, "ui_switch_window", name=title))["data"]
        require(switched.get("switched") is True and switched.get("title") == title,
                "the replacement window was not explicitly selected")
        rebound = envelope(await tool_call(wire, "ui_find_element", **selector))["data"]
        require(
            rebound.get("found") is True and rebound["automationId"] == ACTION,
            "replacement was not independently selectable",
        )
        rebound_sha, path = await capture("rebound", fresh, INITIAL, measured(fresh)[0], "PNG", 640,
                                          format="png", max_width=640)
        require(path not in raster_digests, "rebound capture reused an HD file")
        raster_digests[path] = rebound_sha
        require(all(path.is_file() and digest(path) == sha for path, sha in raster_digests.items()),
                "a previously issued HD file changed or disappeared before stop")
        stopped = envelope(await tool_call(wire, "stop_debug"))
        require(stopped["state"] == "idle", str(stopped))
        require(not any(path.exists() for path in raster_digests), "stop left retained HD files")
        await asyncio.to_thread(target.wait, 10)
    return image_sha


async def raster_admission_journey(wire, app, original, target, artifacts, capture, measured, captures):
    sha, first = await capture("first-ui-call", original, INITIAL, measured(original)[0], "WEBP", 1568,
                               distinct_hd=True)
    (app / "replace.request").touch()
    replacement = await next_report(app, lambda report: report["hwnd"] != original["hwnd"])
    require(replacement["pid"] == target.pid and replacement["processStartTicks"] == original["processStartTicks"]
            and target.is_running(), "replacement is not in the original process lifetime")
    replacement = await observation(app, replacement["sequence"] + 1)
    require(replacement["hwnd"] != original["hwnd"], "replacement did not persist")
    captures.append({"stage": "replacement", "requestId": wire.next_id, "window": replacement})
    inventory = set(artifacts.rglob("*"))
    envelope(await tool_call(wire, "ui_take_screenshot"), refused=True)
    require(set(artifacts.rglob("*")) == inventory and digest(first) == sha,
            "replaced window changed retained artifacts")

    title = "Provider attach fixture"
    switched = envelope(await tool_call(wire, "ui_switch_window", name=title))["data"]
    require(switched.get("switched") is True and switched.get("title") == title,
            "the replacement window was not explicitly selected")
    _, rebound = await capture("explicit-recovery", replacement, INITIAL, measured(replacement)[0], "WEBP", 217,
                               format="unknown-format", max_width=217, distinct_hd=True)
    require(first.is_file() and rebound.is_file(), "HD retention ended before stop")
    captures.append({"stage": "stop", "requestId": wire.next_id})
    stopped = envelope(await tool_call(wire, "stop_debug"))
    require(stopped["state"] == "idle", str(stopped))
    require(not any(artifacts.rglob("*")), "stop left retained HD artifacts")
    await asyncio.to_thread(target.wait, 10)
    return sha


async def raster_evidence_journey(wire, original, cover, target, artifacts, size, evidence_dir, captures):
    def observe_window():
        return window_geometry(int(original["hwnd"]), int(cover["hwnd"]))

    geometry, occluded = observe_window()
    require(occluded and size == (geometry[0]["right"] - geometry[0]["left"], geometry[0]["bottom"] - geometry[0]["top"]),
            "fixture geometry or cover changed before the first capture")

    def files():
        return {path for path in artifacts.rglob("*") if path.is_file()}

    def note(stage, **observed):
        captures.append({"stage": stage, "requestId": wire.next_id, **observed})

    note("omitted-width")
    default = await tool_call(wire, "ui_take_screenshot")
    default_sha, default_path = verify_screenshot(default, original, INITIAL, size, artifacts, "WEBP", 1568,
                                                 distinct_hd=True)
    require(files() == {default_path}, "ordinary capture retained an unexpected file")
    if evidence_dir is not None:
        shutil.copyfile(default_path, evidence_dir / "default.webp")

    def verify_evidence_reply(result, limit, rect):
        _, hd = verify_screenshot(result, original, INITIAL, size, artifacts, "WEBP", limit,
                                  distinct_hd=True, grade="lossless_raster")
        raw, crop = verify_lossless_evidence(result, original, geometry, artifacts, rect)
        paths = {raw, hd} if crop is None else {raw, crop, hd}
        require(len(paths) == (2 if rect is None else 3), "capture paths reused across evidence members")
        require(observe_window() == (geometry, True), "physical geometry or cover changed during capture")
        return raw, crop, hd

    note("raw-with-null-crop")
    raw_only_reply = await tool_call(wire, "ui_take_screenshot", evidence=True, max_width=217,
                                     crop_x=None, crop_y=None, crop_width=None, crop_height=None)
    first_raw, _, first_hd = verify_evidence_reply(raw_only_reply, 217, None)
    retained = {default_path, first_raw, first_hd}
    require(len(retained) == 3 and files() == retained, "raw-only capture did not retain exactly raw and HD")

    scale = geometry[2] / 96
    rect = (size[0] // 2 - round(260 * scale) - 11, size[1] // 2 - 7, 29, 19)
    crop_args = dict(zip(("crop_x", "crop_y", "crop_width", "crop_height"), rect))
    settings = {**crop_args, "evidence": True, "format": "unknown-format", "max_width": 217}
    note("raw-and-crop", settings=settings)
    cropped_reply = await tool_call(wire, "ui_take_screenshot", **settings)
    raw, crop, hd = verify_evidence_reply(cropped_reply, 217, rect)
    retained.update((raw, crop, hd))
    require(len(retained) == 6 and files() == retained, "lossless capture did not retain exactly raw, crop and HD")
    original_digests = {path: digest(path) for path in retained}
    inventory = set(artifacts.rglob("*"))
    if evidence_dir is not None:
        for name, path in (("raw-only.png", first_raw), ("raw-only.webp", first_hd),
                           ("raw.png", raw), ("crop.png", crop), ("cropped-capture.webp", hd)):
            shutil.copyfile(path, evidence_dir / name)

    async def expect_refusal(label, arguments):
        note(label, settings=arguments)
        return envelope(await tool_call(wire, "ui_take_screenshot", **arguments), refused=True)

    for label, arguments in (
        ("partial-crop", {**settings, "crop_height": None}),
        ("crop-without-evidence", crop_args),
        ("outside-by-one", {**settings, "crop_x": size[0] - rect[2] + 1}),
    ):
        refusal = await expect_refusal(label, arguments)
        if label == "outside-by-one":
            require("original raster bounds" in refusal["error"], "crop did not reach original-raster validation")
        require(set(artifacts.rglob("*")) == inventory, f"{label} changed the artifact inventory")

    # Staging remains writable, while publication cannot move a single member into the owned directory.
    committed = hd.parent
    held = committed.with_name("committed-publication-unavailable")
    require(not held.exists() and all(path.parent == committed for path in retained), "unexpected artifact layout")
    committed.rename(held)
    try:
        failure = await expect_refusal("failed-cohort-publication", settings)
        require("retain" in failure["error"], "publication check did not reach a retention failure")
    finally:
        held.rename(committed)
    require(set(artifacts.rglob("*")) == inventory and {path: digest(path) for path in files()} == original_digests,
            "failed capture left staged files or modified a previously retained cohort")

    note("stop")
    stopped = envelope(await tool_call(wire, "stop_debug"))
    require(stopped["state"] == "idle", str(stopped))
    require(not any(artifacts.rglob("*")), "stop left retained evidence or HD files")
    await asyncio.to_thread(target.wait, 10)
    return default_sha


async def raster_geometry_journey(wire, original, cover, target, artifacts, size, evidence_dir, captures):
    def observe_window():
        return window_geometry(int(original["hwnd"]), int(cover["hwnd"]))

    geometry, covered = observe_window()
    bounds = geometry[0]
    require(covered and size == (bounds["right"] - bounds["left"], bounds["bottom"] - bounds["top"]),
            "fixture geometry changed before asserting its target")
    expected = dict(expected_hwnd=int(original["hwnd"]), expected_physical_width=size[0], expected_physical_height=size[1])
    settings = dict(expected, evidence=True, format="jpeg", max_width=217)

    async def capture(stage, arguments):
        captures.append({"stage": stage, "requestId": wire.next_id, "settings": arguments,
                         "window": original, "cover": cover, "geometry": geometry})
        require(observe_window() == (geometry, True), "physical geometry or cover changed before capture")
        result = await tool_call(wire, "ui_take_screenshot", **arguments)
        require(observe_window() == (geometry, True), "physical geometry or cover changed during capture")
        return result

    initial = set(artifacts.rglob("*"))
    for label, arguments in (
        ("incomplete-assertion", dict(settings, expected_physical_height=None)),
        ("assertion-without-evidence", dict(settings, evidence=False)),
        ("zero-hwnd", dict(settings, expected_hwnd=0)),
        ("nonpositive-width", dict(settings, expected_physical_width=-1)),
        ("partial-crop-with-mismatch", dict(settings, expected_physical_width=size[0] + 1, crop_x=size[0])),
    ):
        refused = envelope(await capture(label, arguments), refused=True)
        require("argument" in refused["error"].lower() and set(artifacts.rglob("*")) == initial,
                f"{label} was not rejected at argument admission")

    wrong = envelope(await capture("wrong-hwnd", dict(settings, expected_hwnd=int(cover["hwnd"]))), refused=True)
    require(wrong.get("code") == "PHYSICAL_CAPTURE_PROVENANCE_UNAVAILABLE"
            and set(artifacts.rglob("*")) == initial, "asserting the cover HWND returned the wrong refusal or changed files")

    matched = await capture("matched-geometry", settings)
    sha, hd = verify_screenshot(matched, original, INITIAL, size, artifacts, "JPEG", 217, grade="lossless_raster")
    raw, _ = verify_lossless_evidence(matched, original, geometry, artifacts, None, strict=True)
    inventory = set(artifacts.rglob("*"))
    require({path for path in inventory if path.is_file()} == {raw, hd}, "matched capture did not retain exactly raw and HD")
    digests = {path: digest(path) for path in (raw, hd)}

    different = (size[0] + 19, size[1] + 11)
    mismatch_args = dict(settings, expected_physical_width=different[0], expected_physical_height=different[1],
                         crop_x=size[0], crop_y=0, crop_width=1, crop_height=1)
    mismatch = await capture("size-only-mismatch-outside-crop", mismatch_args)
    meta, inline, _ = verify_preview(mismatch, original, INITIAL, size, 217, "preview_only")
    require(meta["format"] == "jpeg", "size-only mismatch lost the requested HD format in metadata")
    verify_target_comparison(meta, original, size, different)
    require(set(artifacts.rglob("*")) == inventory and {path: digest(path) for path in (raw, hd)} == digests,
            "preview-only capture changed the retained cohort or left staged files")
    if evidence_dir is not None:
        shutil.copyfile(raw, evidence_dir / "matched-raw.png")
        shutil.copyfile(hd, evidence_dir / "matched-hd.jpeg")
        (evidence_dir / "mismatch-preview.webp").write_bytes(inline)

    captures.append({"stage": "stop", "requestId": wire.next_id})
    stopped = envelope(await tool_call(wire, "stop_debug"))
    require(stopped["state"] == "idle" and not any(artifacts.rglob("*")), "stop left strict evidence files")
    await asyncio.to_thread(target.wait, 10)
    return sha


def verify_annotation_pixels(data, encoding, size, boxes, *, marked, numbered=True, expected_marker=INITIAL):
    with Image.open(io.BytesIO(data)) as image:
        require(image.format == encoding and image.size == size, "wrong annotated image encoding or dimensions")
        rgb = image.convert("RGB")
        center = rgb.getpixel((rgb.width // 2, rgb.height // 2))
        require(max(abs(a - b) for a, b in zip(center, expected_marker, strict=True)) <= 20,
                f"wrong annotated visual state at center: {center}; expected {expected_marker}")
        require(not any(color == COVER for color in rgb.getdata()), "capture contains cover pixels")

        def red(x, y):
            r, g, b = rgb.getpixel((x, y))
            if encoding == "PNG":
                return r >= 240 and max(g, b) <= 16
            # Lossy chroma subsampling mixes a two-pixel red line with its neighbors.
            return r >= 130 and r - max(g, b) >= 27

        labels = {}
        for number, box in boxes:
            labels.setdefault(box, []).append(number)
        for (left, top, right, bottom), numbers in labels.items():
            x = (left + right) // 2
            y = (top + bottom) // 2
            border = [(x, bottom), (right, y), (left, y)]
            for px, py in border:
                require(any(red(px + dx, py + dy) for dx, dy in ((0, 0), (1, 0), (-1, 0), (0, 1), (0, -1)))
                        == marked, f"unexpected box pixels at the independently mapped coordinate {px, py}")
            if not (marked and numbered):
                continue
            plate_y = top - 14
            band = range(left - 1, min(right, left + len(numbers) * 18))
            plates = []
            for px in band:
                if red(px, plate_y):
                    if plates and plates[-1][-1] == px - 1:
                        plates[-1].append(px)
                    else:
                        plates.append([px])
            require(len(plates) == len(numbers), f"missing or overlapping number badges above {left, top}")
            for number, columns in zip(numbers, plates, strict=True):
                threshold = 190 if encoding == "PNG" else 150
                strokes = [tuple(px for px in columns if min(rgb.getpixel((px, py))) >= threshold)
                           for py in range(top - 12, top - 2)]
                ink = [row for row in strokes if row]
                bottom = ink[-1] if ink else ()
                if len(ink) < 7:
                    matches = False
                elif number == 1:
                    matches = max(map(len, ink[-2:])) <= 2
                elif number in (2, 3) and len(bottom) >= 3:
                    midpoint = (bottom[0] + bottom[-1]) / 2
                    lower = ink[-2]
                    matches = (sum(lower) / len(lower) < midpoint if number == 2
                               else sum(lower) / len(lower) > midpoint)
                else:
                    matches = False
                require(matches, f"badge above {left, top} does not show element number {number}")


async def raster_annotated_click_journey(wire, app, cover_root, original, cover, target, artifacts, evidence, captures,
                                         *, prompt_linked=False):
    tool = "ui_click_annotated"
    hwnd, cover_hwnd = int(original["hwnd"]), int(cover["hwnd"])
    files = {}

    def receipt(report):
        pointer = report["pointer"]
        require((pointer["pid"], pointer["processStartTicks"], pointer["hwnd"]) ==
                (report["pid"], report["processStartTicks"], report["hwnd"]), "pointer witness names a different window")
        return pointer

    def inventory():
        return {p: digest(p) for p in artifacts.rglob("*") if p.is_file()}

    async def capture(stage, **options):
        row = {"stage": stage, "requestId": wire.next_id}
        captures.append(row)
        result = await tool_call(wire, "ui_take_annotated_screenshot", compact=False, format="png", **options)
        require(not result.get("isError") and [b["type"] for b in result["content"]] == ["image", "text"], str(result))
        preview, text = result["content"]
        meta = json.loads(text["text"])
        inline = base64.b64decode(preview["data"], validate=True)
        path, hd = retained_raster(meta["hd_path"], artifacts, "PNG")
        require(meta["hwnd"] == hwnd and meta["process_id"] == original["pid"] and path not in files
                and hashlib.sha256(hd).hexdigest() == meta["sha256"]
                and hashlib.sha256(inline).hexdigest() == meta["preview_sha256"], "wrong annotation origin or digest")
        files[path] = meta["sha256"]
        row.update(metadata=meta, window=original, cover=cover)
        if evidence is not None:
            (evidence / f"{stage}-hd.png").write_bytes(hd)
            (evidence / f"{stage}-inline.webp").write_bytes(inline)
        window = meta["window_bounds"]
        size = meta["width"], meta["height"]
        bounds = original["annotationGeometry"]["button"]
        width, height = window["right"] - window["left"], window["bottom"] - window["top"]
        box = tuple(int((bounds[key] - window[origin]) * size[axis] / dimension)
                    for key, origin, axis, dimension in (("left", "left", 0, width), ("top", "top", 1, height),
                                                        ("right", "left", 0, width), ("bottom", "top", 1, height)))
        marks = [(mark["id"], box) for mark in meta["elements"] if mark["automationId"] == ACTION]
        verify_annotation_pixels(hd, "PNG", size, marks, marked=bool(marks))
        verify_annotation_pixels(inline, "WEBP", size, marks, marked=bool(marks))
        return meta

    with DesktopWitness() as desktop:
        async def attempt(stage, args, error=None):
            before, foreign = await asyncio.gather(observation(app), observation(cover_root))
            foreground = desktop.foreground()
            require(not desktop.left_down(), "the left button was already held")
            row = {"stage": stage, "requestId": wire.next_id, "before": before, "foreignBefore": foreign, "arguments": args,
                   "foregroundBefore": foreground}
            captures.append(row)
            response = envelope(await tool_call(wire, tool, **args), refused=error is not None)
            current, other = await asyncio.gather(observation(app, before["sequence"]), observation(cover_root, foreign["sequence"]))
            current, other = await asyncio.gather(observation(app, current["sequence"]), observation(cover_root, other["sequence"]))
            row.update(after=current, foreignAfter=other, foregroundAfter=desktop.foreground())
            require_no_delivery(receipt(foreign), receipt(other))
            require(current["annotationOverlayClicks"] == before["annotationOverlayClicks"] == 0
                    and other["invokeCount"] == foreign["invokeCount"] == 0 and not desktop.left_down(),
                    "a decoy changed or the click left a button held")
            require(inventory() == files, "annotated click retook the screenshot or modified evidence")
            if error is not None:
                require(error in response["error"].lower() and "unknown" not in response["error"].lower(), str(response))
                require_no_delivery(receipt(before), receipt(current))
                require(current["invokeCount"] == before["invokeCount"] and desktop.foreground() == foreground,
                        "a refused mark changed the target or foreground")
            else:
                client, dpi = desktop.local(hwnd, point)
                require(response["data"] == {"clicked": True, "element": "Record fixture action", "position": point}, str(response))
                if prompt_linked:
                    row.update(point=point, client=list(client), dpi=dpi, buttonReleased=not desktop.left_down())
                row["signedPair"] = require_delivery(receipt(before), receipt(current), point, client=client, dpi=dpi)
                require(current["invokeCount"] == before["invokeCount"] + 1, "the target action did not run exactly once")

        if prompt_linked:
            from .native_protocol_qualification_desktop import ANNOTATE_LITERAL, MARK_LITERAL, locate

            render_id = wire.next_id
            params = {"name": "debug-visual"}
            rendered = await wire.request("prompts/get", params)
            render = {"request": {"id": render_id, "params": params}, "response": {"result": rendered}}
            locate(render, ANNOTATE_LITERAL)
            locate(render, MARK_LITERAL)
            full = await capture("button-index", max_depth=3, interactive_only=True)
            matches = [row for row in full["elements"] if row["automationId"] == ACTION]
            require(len(matches) == 1 and matches[0]["name"] == "Record fixture action", "Missing original annotation mark")
            bounds = original["annotationGeometry"]["button"]
            point = {axis: (int(bounds[near]) + int(bounds[far])) // 2
                     for axis, near, far in (("x", "left", "right"), ("y", "top", "bottom"))}
            cover_origin = desktop.location(cover_hwnd)
            desktop.place(cover_hwnd, cover["pid"], max(point["x"] + 35, cover_origin[0]), cover_origin[1], -1)
            require(desktop.hit(point) == (hwnd, original["pid"]), "The published mark is still covered")
            await attempt("click-published-mark", {"element_id": matches[0]["id"]})
            captures.append({"stage": "stop", "requestId": wire.next_id})
            stopped = envelope(await tool_call(wire, "stop_debug"))
            require(stopped["state"] == "idle" and (stopped.get("data") or {}).get("success") is True,
                    "stop did not successfully retire the annotated receiver")
            require(not any(artifacts.rglob("*")), "stop left annotation files")
            await asyncio.to_thread(target.wait, 10)
            return full["sha256"]

        await attempt("no-published-annotation", {"element_id": 1}, "no annotation data")
        empty = await capture("empty-index", max_depth=0)
        require(empty["element_count"] == 0 and empty["elements"] == [], "expected an empty interactive index")
        await attempt("no-marks", {"element_id": 1}, "not found")
        full = await capture("button-index")
        matches = [mark for mark in full["elements"] if mark["automationId"] == ACTION]
        require(len(matches) == 1 and matches[0]["name"] == "Record fixture action" and full["generation"] > empty["generation"],
                "the new annotation did not publish the target mark")
        mark = matches[0]["id"]
        bounds = original["annotationGeometry"]["button"]
        point = {axis: int(bounds[near]) + (int(bounds[far]) - int(bounds[near])) // 2
                 for axis, near, far in (("x", "left", "right"), ("y", "top", "bottom"))}
        await attempt("explicit-stale-generation", {"element_id": mark, "generation": empty["generation"]}, "stale")
        await attempt("missing-number", {"element_id": max(row["id"] for row in full["elements"]) + 1}, "not found")
        cover_origin = desktop.location(cover_hwnd)
        desktop.place(cover_hwnd, cover["pid"], point["x"] - 35, point["y"] - 35, -1)
        require(desktop.hit(point) == (cover_hwnd, cover["pid"]), "foreign cover did not occupy the marked point")
        await attempt("wrong-window-overlay", {"element_id": mark}, "visible receiver")
        desktop.place(cover_hwnd, cover["pid"], max(point["x"] + 35, cover_origin[0]), cover_origin[1], -1)
        require(desktop.hit(point) == (hwnd, original["pid"]), "target point is still covered")

        overlay_request = app / "overlay.request"
        overlay_request.touch()
        overlay_report = await next_report(app, lambda row: row["annotationOverlay"] is not None)
        require(overlay_report["annotationOverlay"] == overlay_report["annotationGeometry"]["button"] == bounds
                and overlay_report["annotationOverlayReceivesCenter"],
                "same-window decoy does not receive input at the real button's original center")
        await attempt("same-bounds-different-receiver", {"element_id": mark, "generation": full["generation"]}, "receiver changed")
        overlay_request.unlink()
        await next_report(app, lambda row: row["annotationOverlay"] is None)
        await attempt("click-published-mark", {"element_id": mark})

        (app / "move-annotation.request").touch()
        moved = await next_report(app, lambda row: row["annotationGeometry"]["button"] != bounds)
        require(moved["hwnd"] == original["hwnd"] and desktop.hit(point) == (hwnd, original["pid"]),
                "move case lost the original HWND or made the point foreign")
        await attempt("moved-mark", {"element_id": mark, "generation": full["generation"]}, "receiver changed")

    captures.append({"stage": "stop", "requestId": wire.next_id})
    stopped = envelope(await tool_call(wire, "stop_debug"))
    require(stopped["state"] == "idle" and not any(artifacts.rglob("*")), "stop left annotation files")
    await asyncio.to_thread(target.wait, 10)
    return full["sha256"]


async def raster_annotations_journey(wire, app, original, cover, target, artifacts, evidence, captures):
    expected = {ACTION: ("Record fixture action", "Button"),
                "nativeAnnotationText": ("Annotation text witness", "Text")}
    files = {}

    async def capture(stage, report, options, encoding, *, marked=True, overlapping=False):
        hwnd, cover_hwnd = int(report["hwnd"]), int(cover["hwnd"])
        geometry, covered = window_geometry(hwnd, cover_hwnd)
        bounds, _, dpi = geometry
        require(covered and bounds["left"] < 0 and report["annotationGeometry"],
                "the signed-origin annotation fixture is not covered or has no layout witness")
        width, height = bounds["right"] - bounds["left"], bounds["bottom"] - bounds["top"]
        output_width = min(options.get("max_width", 1568), width)
        size = output_width, max(1, height * output_width // width)
        boxes = {automation_id: tuple(int((rect[key] - bounds[origin]) * size[axis] / (width, height)[axis])
                                     for key, origin, axis in (("left", "left", 0), ("top", "top", 1),
                                                               ("right", "left", 0), ("bottom", "top", 1)))
                 for automation_id, rect in ((ACTION, report["annotationGeometry"]["button"]),
                                             ("nativeAnnotationText", report["annotationGeometry"]["text"]))}
        require((len(set(boxes.values())) == 1) == overlapping, "unexpected annotation fixture overlap")
        row = {"stage": stage, "requestId": wire.next_id, "window": report, "cover": cover,
               "geometry": geometry, "mappedBoxes": boxes, "arguments": options}
        captures.append(row)
        before = _foreground_hwnd()
        with foreground_observer() as transitions:
            result = await tool_call(wire, "ui_take_annotated_screenshot", **options)
        require(before == _foreground_hwnd() and not transitions, "annotation mutated foreground")
        require(window_geometry(hwnd, cover_hwnd) == (geometry, True), "annotation changed fixture geometry")
        require(not result.get("isError") and [b["type"] for b in result["content"]] == ["image", "text"], str(result))
        image, text = result["content"]
        meta = json.loads(text["text"])
        inline = base64.b64decode(image["data"], validate=True)
        require(image["mimeType"] == "image/webp" and meta["preview_sha256"] == hashlib.sha256(inline).hexdigest()
                and (meta["width"], meta["height"], meta["preview_width"]) == (*size, size[0])
                and meta["element_count"] == len(meta["elements"]) and meta["state"] == "running"
                and meta["method"] == "PrintWindow" and meta["hwnd"] == hwnd and meta["process_id"] == report["pid"]
                and meta["window_bounds"] == bounds and meta["dpi"] == dpi, "wrong annotation metadata")
        path, hd = retained_raster(meta["hd_path"], artifacts, encoding)
        require(path not in files and meta["sha256"] == hashlib.sha256(hd).hexdigest()
                and meta["format"] == encoding.lower(), "wrong retained annotation bytes or digest")
        files[path] = meta["sha256"]
        row.update(hdSha256=meta["sha256"], generation=meta["generation"], foregroundBefore=before,
                   foregroundAfter=_foreground_hwnd(), foregroundEvents=transitions)
        if evidence is not None:
            (evidence / f"{stage}-hd.{encoding.lower()}").write_bytes(hd)
            (evidence / f"{stage}-inline.webp").write_bytes(inline)
        numbered_boxes = [(number, boxes[automation_id]) for number, automation_id in enumerate(expected, 1)]
        verify_annotation_pixels(hd, encoding, size, numbered_boxes, marked=marked)
        verify_annotation_pixels(inline, "WEBP", size, numbered_boxes, marked=marked)
        watermark = await observation(app)
        report_after = await observation(app, watermark["sequence"] + 1)
        row.update(receiverWatermark=watermark["sequence"], receiverAfter=report_after)
        require(all(report_after[key] == report[key] for key in ("hwnd", "pid", "processStartTicks", "annotationGeometry"))
                and report_after["invokeCount"] == 0, "annotation mutated the fixture")
        return meta

    captures.append({"stage": "invalid-annotation-arguments", "requestId": wire.next_id})
    invalid = envelope(await tool_call(wire, "ui_take_annotated_screenshot", compositor_fallback=True), refused=True)
    require("argument" in invalid["error"].lower() and not any(artifacts.rglob("*")),
            "annotation accepted a separate capture route")
    compact = await capture("compact-default", original, {}, "WEBP")
    full = await capture("full-reduced", original, {"compact": False, "max_width": 389, "format": "png"}, "PNG")
    require(compact["generation"] == 1 and full["generation"] == 2, "success did not publish a fresh generation")
    rows = full["elements"]
    require([row["id"] for row in rows] == list(range(1, len(rows) + 1))
            and all(set(row) == {"id", "name", "type", "automationId"} for row in rows), "wrong full index contract")
    found = {row["automationId"]: (row["name"], row["type"]) for row in rows if row["automationId"] in expected}
    require(found == expected and [row["automationId"] for row in rows if row["automationId"] in expected]
            == list(expected), "independently known controls missing or out of order in the index")
    require(compact["elements"] == [f"{row['id']}: {row['name'] or row['automationId'] or row['type']}" for row in rows],
            "compact labels or ordering differ from the full index")
    root = await capture("root-only", original, {"compact": False, "max_depth": 0, "interactive_only": False,
                                               "format": "jpeg"}, "JPEG", marked=False)
    require(root["generation"] == 3 and root["element_count"] == 1 and root["elements"][0]["type"] == "Window",
            "annotation depth does not start at the window root")

    (app / "replace.request").touch()
    replacement = await next_report(app, lambda r: r["hwnd"] != original["hwnd"])
    require(replacement["processStartTicks"] == original["processStartTicks"] and replacement["pid"] == target.pid,
            "fixture replacement did not keep the original process birth")
    captures.append({"stage": "stale-root", "requestId": wire.next_id, "window": original, "replacement": replacement})
    refused = envelope(await tool_call(wire, "ui_take_annotated_screenshot"), refused=True)
    require("generation" not in refused and "hd_path" not in refused
            and {p: digest(p) for p in artifacts.rglob("*") if p.is_file()} == files,
            "stale root returned a generation or changed retained files")
    switched = envelope(await tool_call(wire, "ui_switch_window", name="Provider attach fixture"))["data"]
    require(switched.get("switched") is True, "fixture replacement was not explicitly selected")
    fresh = await capture("reselected-fallback", replacement, {"format": "unsupported"}, "WEBP", overlapping=True)
    require(fresh["generation"] == 4 and fresh["elements"] == compact["elements"],
            "failed capture advanced generation or reselected index drifted")
    require({p: digest(p) for p in artifacts.rglob("*") if p.is_file()} == files,
            "annotation replaced or lost a previously issued HD file before stop")
    captures.append({"stage": "stop", "requestId": wire.next_id})
    stopped = envelope(await tool_call(wire, "stop_debug"))
    require(stopped["state"] == "idle" and not any(artifacts.rglob("*")), "stop left annotation files")
    await asyncio.to_thread(target.wait, 10)
    captures.append({"stage": "after-stop", "requestId": wire.next_id})
    after_stop = envelope(await tool_call(wire, "ui_take_annotated_screenshot"), refused=True)
    require("generation" not in after_stop and not any(artifacts.rglob("*")), "retired capture returned an annotation")
    return fresh["sha256"]


def compositor_response(result, row, evidence):
    blocks = result.get("content", [])
    inline = None
    if image := next((block for block in blocks if block["type"] == "image"), None):
        inline = base64.b64decode(image["data"], validate=True)
        if evidence is not None:
            path = evidence / f"{row['stage']}-preview.webp"
            path.write_bytes(inline)
            row["inlinePreview"] = path.name
    text = next((block["text"] for block in blocks if block["type"] == "text"), "{}")
    try:
        metadata = json.loads(text)
    except json.JSONDecodeError:
        metadata = {"error": text}
    if not isinstance(metadata, dict):
        metadata = {"error": text}
    raster = (metadata.get("capture_metadata") or {}).get("raw_raster") or {}
    row["receipt"] = {
        "method": metadata.get("method"), "sourceApi": metadata.get("source_api"),
        "rasterSource": raster.get("raster_source"), "boundsSource": raster.get("bounds_source"),
        "size": [metadata.get("width"), metadata.get("height")],
        "windowBounds": metadata.get("window_bounds"), "clientRect": metadata.get("client_rect"),
        "dpi": metadata.get("dpi"), "variance": metadata.get("printwindow_variance", metadata.get("variance")),
        "fallbackReason": metadata.get("fallback_reason"), "error": metadata.get("error"),
        "code": metadata.get("code"),
    }
    diagnostic = json.dumps({key: row.get(key) for key in ("stage", "geometry", "receipt", "inlinePreview")})
    require(not result.get("isError") and [block["type"] for block in blocks] == ["image", "text"]
            and blocks[0]["mimeType"] == "image/webp" and inline is not None
            and metadata.get("method") == "WindowsGraphicsCapture" and isinstance(metadata.get("compositor"), dict),
            f"WGC was not demonstrated for the calibration window: {diagnostic}")
    reason = metadata.get("fallback_reason")
    variance = metadata.get("printwindow_variance")
    classification = metadata.get("printwindow_classification")
    require((reason == "printwindow_failed" and variance is None and classification is None)
            or (reason == "probable_black_printwindow" and type(variance) in (int, float)
                and math.isfinite(variance) and classification == "probable_black_discarded"),
            f"WGC receipt did not establish missing or probable-black PrintWindow: {diagnostic}")
    return metadata, inline


async def raster_compositor_journey(wire, parent, args, root, seen, captures):
    calibration_title = "WPF Smoke Capture Calibration"
    artifacts = root / "artifacts"
    settings = {"evidence": True, "format": "png", "compositor_fallback": True}
    diagnostic = args.raster_compositor == "diagnostic"
    stock = args.raster_compositor == "stock"
    bridge_image = args.bridge.with_name("FlaUIBridge.dll") if diagnostic else args.bridge
    bridge_sha = digest(bridge_image)

    async def launch(fixture, env):
        started = envelope(await tool_call(wire, "start_debug", program=str(fixture), cwd=str(fixture.parent),
                                          env=env, pre_build=False, stop_at_entry=False))
        require(started["data"]["success"] is True, str(started))

    def owned_children():
        children = parent.children(recursive=True)
        require(any(Path(p.exe()) == args.debugger for p in children if p.is_running()), "wrong launch adapter")
        seen.update(children)
        return children

    async def calibration(mode):
        await launch(args.calibration_fixture, {"NETCOREDBG_TEST_CAPTURE_CALIBRATION": mode})
        async with asyncio.timeout(25):
            while True:
                for child in owned_children():
                    try:
                        hwnd, width, height = _physical_window_for_process(child.pid, calibration_title)
                    except AssertionError as error:
                        if not str(error).startswith("no visible top-level HWND"):
                            raise
                    else:
                        require(_physical_window_for_process(child.pid)[0] == hwnd,
                                "calibration is not the fixture's only visible main window")
                        return child, {"pid": child.pid, "hwnd": hwnd}, (width, height)
                await asyncio.sleep(0.08)

    async def stop(target):
        row = {"stage": "stop", "requestId": wire.next_id, "pid": target.pid,
               "filesBefore": sorted(path.relative_to(artifacts).as_posix() for path in files())}
        captures.append(row)
        stopped = envelope(await tool_call(wire, "stop_debug"))
        require(stopped["state"] == "idle" and not any(artifacts.rglob("*")), "stop left screenshot files")
        await asyncio.to_thread(target.wait, 10)
        row.update(filesAfter=[], survivors=[])

    def files():
        return {path for path in artifacts.rglob("*") if path.is_file()}

    async def screenshot(stage, report, cover, arguments):
        geometry, covered = window_geometry(report["hwnd"], cover["hwnd"])
        require(covered, "calibration must be covered by a distinct owned window")
        before = _foreground_hwnd()
        row = {"stage": stage, "requestId": wire.next_id, "window": report, "cover": cover,
               "geometry": geometry, "covered": covered, "arguments": arguments, "foregroundBefore": before}
        captures.append(row)
        with foreground_observer() as transitions:
            result = await tool_call(wire, "ui_take_screenshot", **arguments)
        row.update(foregroundAfter=_foreground_hwnd(), foregroundEvents=transitions)
        require(row["foregroundAfter"] == before and not transitions, "screenshot changed foreground")
        require(window_geometry(report["hwnd"], cover["hwnd"]) == (geometry, True), "capture target or cover moved")
        return result, row

    def effective_affinity(hwnd):
        affinity = wintypes.DWORD()
        read = ctypes.WinDLL("user32", use_last_error=True).GetWindowDisplayAffinity
        read.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        require(bool(read(hwnd, ctypes.byref(affinity))), "fixture affinity is unavailable")
        return affinity.value

    def verify_compositor(result, report, row, window_size, marker, expected_color, *, mismatch):
        metadata, inline = compositor_response(result, row, args.evidence)
        compositor = metadata["compositor"]
        size = tuple(compositor["frame_content_size"][key] for key in ("width", "height"))
        require((stock or size != window_size)
                and compositor["item_size"] == compositor["frame_content_size"]
                and compositor["frame_time_ticks"] > 0 and compositor["window_closed"] is False
                and compositor["process_identity"]["process_id"] == metadata["process_id"] == report["pid"]
                and metadata["hwnd"] == report["hwnd"]
                and metadata["source_api"] == "GraphicsCaptureItem.CreateForWindow"
                and metadata["capture_authority"] == "hwnd_compositor_frame"
                and metadata["foreground"] == {"mutation_attempted": False}
                and metadata["alternate_attempts"] == 1
                and metadata["capture_policy"] == compositor["policy"] == {
                    "status": "ALLOWED", "affinity": 0, "source_api": "GetWindowDisplayAffinity"}, str(metadata))
        require(metadata["bridge_assembly"]["sha256"] == bridge_sha,
                "the frame did not come from the selected capture assembly")
        if diagnostic:
            require(metadata["fallback_reason"] == "printwindow_failed",
                    "the frame did not follow the controlled primary failure")
        bounds, client, dpi = row["geometry"]
        require(all(metadata["window_bounds"][key] == value for key, value in bounds.items())
                and all(metadata["client_rect"][key] == value for key, value in client.items())
                and metadata["dpi"] == dpi, "independent Win32 geometry differs from native evidence")
        with Image.open(io.BytesIO(inline)) as preview:
            point = (marker[0] * preview.width // size[0], marker[1] * preview.height // size[1])
            rgb = preview.convert("RGB").getpixel(point)
            require(preview.format == "WEBP" and preview.size == (metadata["width"], metadata["height"])
                    and hashlib.sha256(inline).hexdigest() == metadata["preview_sha256"]
                    and all(abs(actual - expected) <= 12 for actual, expected in zip(rgb, expected_color, strict=True)),
                    "compositor preview does not show the fixture marker")
        row.update(rasterSize=size, marker=marker, markerRgb=expected_color, frameTimeTicks=compositor["frame_time_ticks"])
        label = row["stage"]
        arguments = row["arguments"]
        if "expected_hwnd" in arguments:
            actual = {"hwnd": report["hwnd"], "width": size[0], "height": size[1], "unit": "physical_px",
                      "coordinate_space": "raw_raster", "bounds_source": "compositor_frame_content"}
            expected = {"hwnd": arguments["expected_hwnd"], "width": arguments["expected_physical_width"],
                        "height": arguments["expected_physical_height"], "unit": "physical_px", "coordinate_space": "raw_raster"}
            differences = [key for key in ("width", "height") if actual[key] != expected[key]]
            require(bool(differences) == mismatch, "unexpected frame comparability")
            physical = {"status": "mismatch" if mismatch else "matched", "actual": actual,
                        "expected": expected, "mismatch_fields": differences}
            if mismatch:
                physical["code"] = "PHYSICAL_CAPTURE_MISMATCH"
            require(metadata["physical_target"] == physical
                    and metadata["target_comparability"] == {**physical, "status": physical["status"].upper()}, str(metadata))
            if mismatch:
                require(metadata["evidence_grade"] == "preview_only"
                        and not any(key.startswith(("raw_", "crop_", "hd_")) for key in metadata), str(metadata))
                return size
            require(metadata["capture_metadata"]["raw_raster"] == {
                "width": size[0], "height": size[1], "unit": "physical_px", "coordinate_space": "raw_raster",
                "raster_source": "WindowsGraphicsCapture", "bounds_source": "compositor_frame_content",
            }, str(metadata))
        raw_path, raw = retained_raster(metadata["raw_path"], artifacts, "PNG")
        hd_path, hd = retained_raster(metadata["hd_path"], artifacts, "PNG")
        digest = hashlib.sha256(raw).hexdigest()
        with Image.open(io.BytesIO(raw)) as raster:
            rgb = raster.convert("RGB")
            require(raster.format == "PNG" and raster.size == size and rgb.getpixel(marker) == expected_color
                    and not any(color == COVER for color in rgb.getdata()), "wrong raw WGC pixels")
            if stock:
                require(rgb.getpixel((size[0] // 2, size[1] // 2)) == (0, 0, 0),
                        "the dark calibration background is absent")
        require(metadata["evidence_grade"] == "compositor_window_raster" and metadata["raw_sha256"] == digest
                and (metadata["raw_width"], metadata["raw_height"]) == size and metadata["raw_mime"] == "image/png"
                and metadata["sha256"] == digest and hd == raw and raw_path != hd_path, str(metadata))
        if args.evidence is not None:
            (args.evidence / f"{label}-raw.png").write_bytes(raw)
            (args.evidence / f"{label}-hd.png").write_bytes(hd)
            row["media"] = {"raw": f"{label}-raw.png", "hd": f"{label}-hd.png"}
        row.update(rawSha256=digest)
        return compositor["frame_time_ticks"], digest, {raw_path, hd_path}

    async def verify_printwindow(cover):
        app = root / "target"
        app.mkdir()
        await launch(args.fixture, {"PROVIDER_ATTACH_ORACLE_DIR": str(app), "NATIVE_WPF_JOURNEY_ROLE": "target"})
        first = await observation(app)
        target = psutil.Process(first["pid"])
        require(target in owned_children(), "PrintWindow fixture is not owned by the installed host")
        first = {**first, "hwnd": int(first["hwnd"])}
        require(cover["pid"] != target.pid and cover["hwnd"] != first["hwnd"], "cover is not independent")
        async with asyncio.timeout(8):
            while not window_observation(first["hwnd"], cover["hwnd"])[1]:
                await asyncio.sleep(0.1)
        for label, arguments in (("without-evidence", dict(settings, evidence=False)),
                                 ("non-boolean", dict(settings, compositor_fallback=1))):
            result, _ = await screenshot(label, first, cover, arguments)
            require("argument" in envelope(result, refused=True)["error"].lower() and not files(),
                    "the compositor opt-in accepted invalid arguments")
        size, _ = window_observation(first["hwnd"], cover["hwnd"])
        printed, row = await screenshot("usable-printwindow", first, cover, settings)
        meta, _, _ = verify_preview(printed, first, INITIAL, size, 1568, "lossless_raster")
        require(meta["method"] == "PrintWindow" and meta["flags"] == 2 and "compositor" not in meta
                and "alternate_attempts" not in meta and meta["foreground"] == {"mutation_attempted": False}, str(meta))
        raw, png = retained_raster(meta["raw_path"], artifacts, "PNG")
        require(hashlib.sha256(png).hexdigest() == meta["raw_sha256"], "PrintWindow raw digest mismatch")
        verify_pixels(png, "PNG", size, INITIAL)
        if args.evidence is not None:
            shutil.copyfile(raw, args.evidence / "usable-printwindow-raw.png")
        await stop(target)

    _enable_per_monitor_dpi_coordinates()
    async with unbound_witness(args.fixture, root / "cover", role="cover") as cover:
        cover = {**cover, "hwnd": int(cover["hwnd"])}
        if not (diagnostic or stock):
            target, report, _ = await calibration("compositor-protected")
            hwnd = report["hwnd"]
            require(effective_affinity(hwnd) == 0x11, "fixture is not protected by Windows")
            request = settings
            witness = {}
            if getattr(args, "exact_protected", False):
                from tests.native_provider_fields import process_session

                foreign = psutil.Process(cover["pid"])
                observer = psutil.Process()

                def sample():
                    owner = {"pid": target.pid, "hwnd": _physical_window_for_process(target.pid, calibration_title)[0],
                             "birth": target.create_time(), "session": process_session(target), "image": target.exe()}
                    other = {"pid": foreign.pid, "hwnd": _physical_window_for_process(foreign.pid)[0],
                             "birth": foreign.create_time(), "session": process_session(foreign), "image": foreign.exe()}
                    session = process_session(observer)
                    children = owned_children()
                    require(owner["hwnd"] == hwnd != other["hwnd"] == cover["hwnd"]
                            and target in children and foreign not in children and target.pid != foreign.pid
                            and Path(owner["image"]) in (args.calibration_fixture.with_suffix(".exe"), args.fixture_runtime)
                            and Path(other["image"]) == args.fixture.with_suffix(".exe")
                            and type(session) is int and session > 0
                            and owner["session"] == other["session"] == process_session(parent) == session,
                            "protected window and independent cover lack an exact shared session")
                    return {"target": owner, "cover": other, "session": session, "affinity": effective_affinity(hwnd),
                            "hostPid": parent.pid}

                before = sample()
                bounds = window_geometry(hwnd, cover["hwnd"])[0][0]
                request = dict(settings, expected_hwnd=hwnd,
                               expected_physical_width=bounds["right"] - bounds["left"],
                               expected_physical_height=bounds["bottom"] - bounds["top"])
                witness = {"before": before, "filesBefore": sorted(map(str, files()))}
            refusal, row = await screenshot("protected-affinity", report, cover, request)
            error = envelope(refusal, refused=True)
            row.update(affinity=0x11, refusal=error, filesBefore=[], filesAfter=[])
            if witness:
                after = sample()
                require(before == after and before["affinity"] == 0x11 and not witness["filesBefore"],
                        "protected capture changed the original receiver or already had retained files")
                row.update(witness, after=after)
            require(error.get("code") == "PHYSICAL_CAPTURE_PROVENANCE_UNAVAILABLE"
                    and "policy forbids" in error["error"] and not files(), str(error))
            await stop(target)
            if args.raster_compositor == "protected":
                return None

        if args.raster_compositor == "full":
            await verify_printwindow(cover)

        target, report, size = await calibration(
            "compositor-dark-marker" if stock else "compositor-marker",
        )
        hwnd = report["hwnd"]
        require(cover["pid"] != target.pid and cover["hwnd"] != hwnd, "calibration and cover are not independent")
        if stock:
            marker = _repaint_compositor_marker(hwnd, target.pid, 0)
            result, row = await screenshot("stock-compositor-frame", report, cover, settings)
            _, raw_sha, expected_files = verify_compositor(
                result, report, row, size, marker, CALIBRATION_RGB, mismatch=False,
            )
            require(files() == expected_files, "stock WGC retained unexpected files")
            await stop(target)
            return raw_sha
        case = dict(settings, expected_hwnd=hwnd, expected_physical_width=size[0], expected_physical_height=size[1])
        if args.raster_compositor == "full":
            wrong, _ = await screenshot("wrong-hwnd", report, cover, dict(case, expected_hwnd=cover["hwnd"]))
            require(envelope(wrong, refused=True)["code"] == "PHYSICAL_CAPTURE_PROVENANCE_UNAVAILABLE" and not files(),
                    "screenshot accepted a foreign HWND or saved pixels")
        marker = _repaint_compositor_marker(hwnd, target.pid, 0)
        mismatch, row = await screenshot("physical-window-size-is-not-frame-size", report, cover, case)
        frame_size = verify_compositor(mismatch, report, row, size, marker, CALIBRATION_RGB, mismatch=True)
        require(not files(), "WGC geometry refusal retained screenshot files")
        frames = []
        for state, color in enumerate((CALIBRATION_RGB, (222, 18, 192))):
            point = _repaint_compositor_marker(hwnd, target.pid, state)
            arguments = settings if state == 0 else dict(case, expected_physical_width=frame_size[0],
                                                        expected_physical_height=frame_size[1])
            result, row = await screenshot(f"compositor-frame-{state}", report, cover, arguments)
            frames.append(verify_compositor(result, report, row, size, point, color, mismatch=False))
        require(frames[0][0] < frames[1][0] and frames[0][1] != frames[1][1]
                and files() == frames[0][2] | frames[1][2], "frames were stale or retained unexpected files")
        await stop(target)
    return frames[-1][1]


async def raster_bitblt_journey(wire, parent, args, root, seen, captures):
    target_dir = root / "target"
    target_dir.mkdir()
    artifacts = root / "artifacts"
    trace = root / "controlled-primary.log"
    started = envelope(await tool_call(
        wire, "start_debug", program=str(args.fixture), cwd=str(args.fixture.parent),
        env={"PROVIDER_ATTACH_ORACLE_DIR": str(target_dir), "NATIVE_WPF_JOURNEY_ROLE": "target"},
        pre_build=False, stop_at_entry=False, stealth_mode=False,
    ))
    require(started["data"]["success"] is True, str(started))
    target = await observation(target_dir)
    target_pid, hwnd = target["pid"], int(target["hwnd"])
    children = parent.children(recursive=True)
    child = psutil.Process(target_pid)
    require(child in children and any(Path(p.exe()) == args.debugger for p in children if p.is_running()),
            "wrong installed debugger or target")
    seen.update(children)
    _enable_per_monitor_dpi_coordinates()

    def affinity():
        read = ctypes.WinDLL("user32", use_last_error=True).GetWindowDisplayAffinity
        read.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        value = wintypes.DWORD()
        require(bool(read(hwnd, ctypes.byref(value))), "fixture affinity is unknown")
        return value.value

    def files():
        return {p for p in artifacts.rglob("*") if p.is_file()}

    def trace_lines():
        return trace.read_text(encoding="utf-8").splitlines() if trace.exists() else []

    async with unbound_witness(args.fixture, root / "foreground-witness") as witness:
        saved = int(witness["hwnd"])
        require(saved != hwnd and witness["pid"] != target_pid, "foreground witness is not independent")
        async with asyncio.timeout(8):
            while _foreground_hwnd() != saved:
                await asyncio.sleep(0.05)
        geometry, _ = window_geometry(hwnd, saved)
        bounds, client, dpi = geometry
        size = (bounds["right"] - bounds["left"], bounds["bottom"] - bounds["top"])
        settings = {"evidence": True, "format": "png"}

        async def take(stage, arguments, expected_trace, active=False):
            before = len(trace_lines())
            row = {"stage": stage, "requestId": wire.next_id, "arguments": arguments,
                   "window": target, "witness": witness, "geometry": geometry,
                   "foregroundBefore": _foreground_hwnd(), "affinityBefore": affinity()}
            captures.append(row)
            require(row["foregroundBefore"] == saved and row["affinityBefore"] == 0,
                    "the baseline foreground or capture policy changed")
            with foreground_observer() as events:
                result = await tool_call(wire, "ui_take_screenshot", **arguments)
            row.update(foregroundAfter=_foreground_hwnd(), foregroundEvents=events, affinityAfter=affinity(),
                       nativeAttempts=trace_lines()[before:])
            require([handle for handle, _ in events] == ([hwnd, saved] if active else [])
                    and row["foregroundAfter"] == saved and row["affinityAfter"] == 0
                    and window_geometry(hwnd, saved)[0] == geometry, str(row))
            require(row["nativeAttempts"] == expected_trace, str(row))
            return result

        first = await take("first-plain-no-foreground-authority", settings, ["primary-black-injected"])
        require(envelope(first, refused=True)["error"] and not files(), "first plain call published pixels")
        mismatch = dict(settings, expected_hwnd=hwnd, expected_physical_width=size[0] + 1,
                        expected_physical_height=size[1] + 1)
        wrong = await take("typed-size-mismatch-preview-only", mismatch, ["primary-black-injected", "alternate"], True)
        wrong_meta, _, _ = verify_preview(wrong, target, INITIAL, size, 1568, "preview_only")
        verify_target_comparison(wrong_meta, target, size, (size[0] + 1, size[1] + 1))
        require(not files(), "typed size mismatch retained evidence")
        prior = envelope(await tool_call(wire, "ui_find_element", automation_id="nativeBindingAction"))
        require(prior["data"]["found"] is True, "prior real provider observation did not find the fixture")
        result = await take("prior-observation-typed-bitblt", settings, ["primary-black-injected", "alternate"], True)
        meta, inline, _ = verify_preview(result, target, INITIAL, size, 1568, "typed_bitblt_fallback")
        require(meta["method"] == "BitBlt" and meta["fallback"] == "flash-focus"
                and meta["fallback_reason"] == "probable_black_printwindow"
                and meta["source_api"] == "GetWindowDC" and meta["rop"] == "SRCCOPY"
                and meta["authority"] == meta["capture_authority"] == "foreground_window_gdi_raster"
                and meta["alternate_attempts"] == 1 and meta["dpi"] == dpi
                and meta["printwindow_classification"] == "probable_black_discarded"
                and meta["printwindow_analysis"] == {"classification": "PROBABLE_BLACK_FRAME", "variance": 0}
                and meta["capture_policy"] == {"status": "ALLOWED", "affinity": 0,
                                              "source_api": "GetWindowDisplayAffinity"}, str(meta))
        require(meta["bridge_assembly"]["sha256"] == digest(args.bridge.with_name("FlaUIBridge.dll")),
                "receipt came from a different capture assembly")
        snapshot = {"hwnd": hwnd, "process_id": target_pid, "dpi": dpi,
                    "client_rect": dict(client, unit="physical_px", coordinate_space="client", source_api="GetClientRect"),
                    "window_bounds": dict(bounds, unit="physical_px", coordinate_space="screen", source_api="GetWindowRect")}
        require(meta["capture_stability"] == {"before": snapshot, "after": snapshot}
                and meta["client_rect"] == snapshot["client_rect"] and meta["window_bounds"] == snapshot["window_bounds"], str(meta))
        foreground = meta["foreground"]
        require(foreground["activation"]["attempted"] is True and foreground["activation"]["verified"] is True
                and foreground["activation"]["foreground_hwnd"] == hwnd
                and foreground["restoration"]["required"] is True and foreground["restoration"]["attempted"] is True
                and foreground["restoration"]["verified"] is True and foreground["restoration"]["foreground_hwnd"] == saved
                and foreground["restoration"]["process_id"] == witness["pid"], str(foreground))
        raw_path, raw = retained_raster(meta["raw_path"], artifacts, "PNG")
        hd_path, hd = retained_raster(meta["hd_path"], artifacts, "PNG")
        raw_sha = hashlib.sha256(raw).hexdigest()
        require(meta["raw_sha256"] == raw_sha and (meta["raw_width"], meta["raw_height"]) == size
                and meta["sha256"] == raw_sha and hd == raw and files() == {raw_path, hd_path}
                and meta["target_comparability"] == {"status": "UNASSERTED"}
                and meta["capture_metadata"]["raw_raster"] == {
                    "width": size[0], "height": size[1], "unit": "physical_px", "coordinate_space": "window",
                    "raster_source": "BitBlt", "bounds_source": "GetWindowRect",
                }, str(meta))
        verify_pixels(raw, "PNG", size, INITIAL)
        if args.evidence is not None:
            (args.evidence / "diagnostic-bitblt-raw.png").write_bytes(raw)
            (args.evidence / "diagnostic-bitblt-hd.png").write_bytes(hd)
            (args.evidence / "diagnostic-bitblt-preview.webp").write_bytes(inline)
            captures[-1]["media"] = {"raw": "diagnostic-bitblt-raw.png", "hd": "diagnostic-bitblt-hd.png"}
        before = sorted(path.relative_to(artifacts).as_posix() for path in files())
        compositor = await take("opt-in-compositor-never-bitblt", dict(settings, compositor_fallback=True),
                                ["primary-black-injected", "compositor"])
        if len(compositor["content"]) == 1:
            require(envelope(compositor, refused=True)["code"] == "PHYSICAL_CAPTURE_PROVENANCE_UNAVAILABLE"
                    and files() == {raw_path, hd_path}, "compositor refusal retained files")
        else:
            routed, _ = compositor_response(compositor, captures[-1], args.evidence)
            frame = routed["compositor"]["frame_content_size"]
            captures[-1]["rasterSize"] = [frame["width"], frame["height"]]
            if args.evidence is not None:
                media = {}
                for role in ("raw", "hd"):
                    _, data = retained_raster(routed[f"{role}_path"], artifacts, "PNG")
                    label = f"opt-in-compositor-{role}.png"
                    (args.evidence / label).write_bytes(data)
                    media[role] = label
                captures[-1]["media"] = media
        after = sorted(path.relative_to(artifacts).as_posix() for path in files())
        captures[-1].update(filesBefore=before, filesAfter=after)
        row = {"stage": "stop", "requestId": wire.next_id, "pid": target_pid, "filesBefore": after}
        captures.append(row)
        stopped = envelope(await tool_call(wire, "stop_debug"))
        require(stopped["state"] == "idle" and not any(artifacts.rglob("*")), "stop left capture files")
        await asyncio.to_thread(child.wait, 10)
        row.update(filesAfter=[], survivors=[])
    return raw_sha


async def qualify(args: argparse.Namespace, *, prompt_linked=False) -> dict:
    require_runner(args.sha)
    temp = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
    binaries = ("host", "bridge", "fixture", "debugger")
    if args.raster_compositor:
        require(args.calibration_fixture is not None, "compositor journeys require --calibration-fixture")
        binaries += ("calibration_fixture",)
    for key in binaries:
        path = getattr(args, key).resolve(strict=True)
        require(path.is_relative_to(temp), f"{key} outside runner scratch")
        setattr(args, key, path)
    root = args.root.resolve()
    require(root.is_relative_to(temp), "invalid scratch path")
    if args.evidence is not None:
        args.evidence = args.evidence.resolve()
        require(args.evidence.is_relative_to(temp) and not args.evidence.is_relative_to(root)
                and not root.is_relative_to(args.evidence), "invalid evidence directory")
        args.evidence.mkdir()
    root.mkdir()
    frames = [] if args.evidence is not None else None
    captures: list[dict] = []
    try:
        artifacts = root / "artifacts"
        artifacts.mkdir()
        watched = {args.host, args.bridge, args.debugger, args.fixture.with_suffix(".exe")}
        if args.raster_compositor:
            watched.add(args.calibration_fixture.with_suffix(".exe"))
        if runtime := getattr(args, "fixture_runtime", None):
            watched.add(runtime)
        controlled_env = {}
        if args.raster_compositor == "diagnostic" or args.raster_bitblt_diagnostic:
            require(args.bridge.name == "TypedBitBltFallbackBridgeHost.exe", "diagnostic requires the test-only bridge")
            source = Path(__file__).resolve().parents[1] / "bridge/Commands/ScreenshotCommands.cs"
            controlled_env = {
                ("NETCOREDBG_TYPED_BITBLT_CONTROLLED_BLACK_PRIMARY" if args.raster_bitblt_diagnostic
                 else "NETCOREDBG_TYPED_BITBLT_CONTROLLED_NULL_PRIMARY"): "1",
                "NETCOREDBG_TYPED_BITBLT_TRACE_FILE": str(root / "controlled-primary.log"),
                "NETCOREDBG_TYPED_BITBLT_SOURCE_SHA256": digest(source),
            }
        require(not bundle_processes(watched), "bundle processes already present")
        with (root / "host.stderr").open("wb") as diagnostics:
            launch_env = args.launch_env if prompt_linked else getattr(args, "peer_environment", os.environ)
            host = await asyncio.create_subprocess_exec(
                str(args.host),
                "--legacy-compat",
                cwd=root,
                env={
                    **launch_env,
                    "NETCOREDBG_PATH": str(args.debugger),
                    "FLAUI_BRIDGE_PATH": str(args.bridge),
                    "NETCOREDBG_MCP_ARTIFACT_ROOT": str(artifacts),
                    **controlled_env,
                    **({"NETCOREDBG_SCREENSHOT_MAX_WIDTH": str(IGNORED_SCREENSHOT_DEFAULT_WIDTH),
                        "NETCOREDBG_SCREENSHOT_QUALITY": str(ADMISSION_QUALITY)} if args.raster_admission or args.raster_evidence else {}),
                },
                stdout=subprocess.PIPE,
                stdin=subprocess.PIPE,
                stderr=diagnostics,
                limit=8 * 1024 * 1024,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        parent = psutil.Process(host.pid)
        seen = {parent}
        try:
            async with asyncio.timeout(150):
                sha = await fixture_journey(Wire(host, frames=frames), parent, args, root, seen, captures,
                                            prompt_linked=prompt_linked)
        finally:
            tail, alive = await drain_owned_raster_peer(host, seen, watched)
        require(
            not any(artifacts.rglob("*")) and not any(root.rglob("*.png")),
            "unexpected capture files",
        )
        if controlled_env:
            trace = root / "controlled-primary.log"
            require(args.raster_bitblt_diagnostic or
                    trace.read_text(encoding="utf-8").splitlines() == ["primary-unavailable-injected", "compositor"] * 3,
                    "controlled diagnostic did not observe one primary fault and one real compositor call per request")
            identity = json.loads(trace.with_suffix(".log.identity.json").read_text(encoding="utf-8"))
            require(identity["source_identity"] == controlled_env["NETCOREDBG_TYPED_BITBLT_SOURCE_SHA256"]
                    and identity["bridge_assembly"]["sha256"] == digest(args.bridge.with_name("FlaUIBridge.dll")),
                    "controlled bridge identity differs from the exact test assembly")
    except BaseException:
        if (root / "host.stderr").exists():
            print(
                (root / "host.stderr").read_text(encoding="utf-8", errors="replace")[-4000:],
                flush=True,
            )
        raise
    finally:
        try:
            if args.evidence is not None:
                (args.evidence / "frames.json").write_text(json.dumps(frames), encoding="utf-8")
                (args.evidence / "captures.json").write_text(json.dumps(captures), encoding="utf-8")
                if (root / "host.stderr").is_file():
                    shutil.copyfile(root / "host.stderr", args.evidence / "host.stderr")
                for name in ("controlled-primary.log", "controlled-primary.log.identity.json",
                             "controlled-primary.log.foreground.jsonl"):
                    if (root / name).is_file():
                        shutil.copyfile(root / name, args.evidence / name)
        finally:
            shutil.rmtree(root)
    require(not root.exists(), "journey scratch remains")
    return {
        "sha": args.sha,
        "legacy_wire": True,
        **({"default_width_1568": True, "lossless_crop": True, "first_publication_failure_cleaned": True,
            "invalid_crops_refused": True, "stop_removed_evidence_files": True}
           if args.raster_evidence else {}),
        **({"wrong_hwnd_refused": True, "matched_geometry": True, "size_mismatch_preview_only": True,
            "stop_removed_evidence_files": True} if args.raster_geometry else {}),
        **({"guarded_wgc_frames": True, "distinct_frame_geometry": True, "protected_fixture_refused": True,
            "foreground_unchanged": True} if args.raster_compositor in ("full", "retry") else {}),
        **({"stock_wgc_frame": True, "natural_fallback_proven": True, "foreground_unchanged": True}
           if args.raster_compositor == "stock" else {}),
        **({"real_wgc_frames_diagnostic": True, "controlled_primary_failure": True,
            "natural_fallback_proven": False} if args.raster_compositor == "diagnostic" else {}),
        **({"real_bitblt_and_foreground_diagnostic": True, "controlled_black_primary": True,
            "natural_fallback_proven": False} if args.raster_bitblt_diagnostic else {}),
        **({"printwindow_grade_preserved": True} if args.raster_compositor == "full" else {}),
        **({"original_window_annotation_pixels": True, "compact_and_full_index": True,
            "stale_annotation_capture_refused": True, "stop_removed_hd_files": True} if args.raster_annotations else {}),
        **({"annotated_click_signed_pair": True, "stop_removed_hd_files": True,
            **({"stale_and_wrong_receiver_refused": True} if not prompt_linked else {})}
           if args.raster_annotated_click else {}),
        **({"stale_capture_refused": True, "decoy_unchanged": True}
           if not (args.raster_evidence or args.raster_geometry or args.raster_compositor or args.raster_annotations
                   or args.raster_annotated_click or args.raster_bitblt_diagnostic) else {}),
        **({"capture_before_lookup": True, "explicit_recovery": True, "stop_removed_hd_files": True}
           if args.raster_admission else {}),
        **({"found": True, "invoked_once": True, "post_action_window_pixels": True, "stale_action_refused": True}
           if not (args.raster_admission or args.raster_evidence or args.raster_geometry or args.raster_compositor
                   or args.raster_annotations or args.raster_annotated_click or args.raster_bitblt_diagnostic) else {}),
        "clean": True,
        "natural_eof": True,
        **({"exitCode": host.returncode, "stdoutBytesAfterClose": len(tail), "remainingPids": [p.pid for p in alive],
            "observedPids": sorted(p.pid for p in seen), "hostPid": host.pid} if prompt_linked else {}),
        "processExit": {"pid": host.pid, "exitCode": host.returncode, "tailBytes": len(tail),
                        "survivors": [child.pid for child in alive]},
        "image_sha256": sha,
        **{
            key + "_sha256": digest(getattr(args, key))
            for key in binaries
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sha", required=True)
    for name in ("host", "bridge", "debugger", "fixture", "root"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--calibration-fixture", type=Path)
    branch = parser.add_mutually_exclusive_group()
    branch.add_argument("--raster-admission", action="store_true")
    branch.add_argument("--raster-evidence", action="store_true")
    branch.add_argument("--raster-geometry", action="store_true")
    branch.add_argument("--raster-annotations", action="store_true")
    branch.add_argument("--raster-annotated-click", action="store_true")
    branch.add_argument("--raster-compositor", dest="raster_compositor", action="store_const", const="full")
    branch.add_argument("--raster-compositor-retry", dest="raster_compositor", action="store_const", const="retry",
                        help="run only the protected-affinity and guarded WGC cases")
    branch.add_argument("--raster-compositor-stock", dest="raster_compositor", action="store_const", const="stock",
                        help="exercise unmodified capture on one dark, borderless composition window")
    branch.add_argument("--raster-compositor-diagnostic", dest="raster_compositor", action="store_const", const="diagnostic",
                        help="exercise real WGC with a controlled failed primary in a test-only bridge")
    branch.add_argument("--raster-bitblt-diagnostic", action="store_true",
                        help="exercise real typed BitBlt with a controlled black primary in a test-only bridge")
    options = parser.parse_args()
    summary = asyncio.run(qualify(options))
    if options.evidence is not None:
        (options.evidence / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    print("NATIVE_WPF_JOURNEY_PASS", json.dumps(summary), flush=True)
