"""Exercise the packaged compatibility tools against covered, test-owned WPF windows."""

from __future__ import annotations

import argparse
import asyncio
import base64
import ctypes
import hashlib
import io
import json
import os
import shutil
import subprocess
from ctypes import wintypes
from pathlib import Path

import psutil
from PIL import Image

from tests.installed_reference_consumer import PROTOCOL, Wire, require
from tests.native_target_binding_consumer import (
    ACTION,
    bundle_processes,
    digest,
    observation,
    require_runner,
    unbound_witness,
)

INITIAL = (36, 59, 225)
INVOKED = (26, 196, 86)
COVER = (221, 40, 156)
FRAME = (243, 226, 193)
IGNORED_SCREENSHOT_DEFAULT_WIDTH = 173
ADMISSION_QUALITY = 42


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
    require(path.is_absolute() and not path.is_symlink(), "invalid retained file path")
    path = path.resolve(strict=True)
    require(path.is_relative_to(artifact_root) and path.suffix == "." + encoding.lower(),
            "file is not retained in the session's artifact root in the requested format")
    return path, path.read_bytes()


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
    captures: list[dict],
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
    if args.raster_geometry:
        for field in ("expected_hwnd", "expected_physical_width", "expected_physical_height"):
            require(screenshot_schema[field]["type"] == ["integer", "null"] and screenshot_schema[field]["default"] is None,
                    f"{field} is not an optional nullable integer on the installed tool")
    app = root / "target"
    app.mkdir()
    started = envelope(
        await tool_call(
            wire,
            "start_debug",
            program=str(args.fixture),
            cwd=str(args.fixture.parent),
            env={"PROVIDER_ATTACH_ORACLE_DIR": str(app), "NATIVE_WPF_JOURNEY_ROLE": "target",
                 **({"NATIVE_WPF_JOURNEY_WIDE": "1"} if args.raster_evidence else {})},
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
    if not (args.raster_admission or args.raster_evidence or args.raster_geometry):
        found = envelope(await tool_call(wire, "ui_find_element", **selector))["data"]
        require(
            found.get("found") is True
            and found["automationId"] == ACTION
            and found["controlType"] == "Button",
            str(found),
        )
    async with unbound_witness(args.fixture, root / "cover", role="cover") as other:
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
        raster_paths = set()
        cases = [("default", {}, "WEBP", 1568), ("narrow", {"format": "webp", "max_width": 113}, "WEBP", 113),
                 ("jpeg", {"format": "jpeg", "max_width": 320}, "JPEG", 320),
                 ("png", {"format": "png", "max_width": 4096}, "PNG", 4096)]
        for label, settings, encoding, max_width in cases:
            before, path = await capture(label, original, INITIAL, size, encoding, max_width, **settings)
            require(path not in raster_paths, "two distinct captures reused an HD file")
            raster_paths.add(path)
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
        raster_paths.add(path)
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
        _, path = await capture("rebound", fresh, INITIAL, measured(fresh)[0], "PNG", 640,
                                format="png", max_width=640)
        raster_paths.add(path)
        require(all(path.is_file() for path in raster_paths), "HD retention ended before stop")
        stopped = envelope(await tool_call(wire, "stop_debug"))
        require(stopped["state"] == "idle", str(stopped))
        require(not any(path.exists() for path in raster_paths), "stop left retained HD files")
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


async def qualify(args: argparse.Namespace) -> dict:
    require_runner(args.sha)
    temp = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
    for key in ("host", "bridge", "fixture", "debugger"):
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
        require(not bundle_processes(watched), "bundle processes already present")
        with (root / "host.stderr").open("wb") as diagnostics:
            host = await asyncio.create_subprocess_exec(
                str(args.host),
                "--legacy-compat",
                cwd=root,
                env={
                    **os.environ,
                    "NETCOREDBG_PATH": str(args.debugger),
                    "FLAUI_BRIDGE_PATH": str(args.bridge),
                    "NETCOREDBG_MCP_ARTIFACT_ROOT": str(artifacts),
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
                sha = await fixture_journey(Wire(host, frames=frames), parent, args, root, seen, captures)
        finally:
            host.stdin.close()
            try:
                async with asyncio.timeout(20):
                    tail = await host.stdout.read()
                    await host.wait()
                require(not tail, "unclaimed data on MCP stdout after stdin EOF")
            except TimeoutError:
                host.kill()
                await host.wait()
                raise
        _, alive = await asyncio.to_thread(psutil.wait_procs, list(seen), timeout=10)
        require(
            host.returncode == 0 and not alive and not bundle_processes(watched),
            "owned process cleanup incomplete",
        )
        require(
            not any(artifacts.rglob("*")) and not any(root.rglob("*.png")),
            "unexpected capture files",
        )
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
        finally:
            shutil.rmtree(root)
    require(not root.exists(), "journey scratch remains")
    return {
        "sha": args.sha,
        "legacy_wire": True,
        **({"default_width_1568": True, "lossless_crop": True, "cohort_publication_rolled_back": True,
            "invalid_crops_refused": True, "stop_removed_evidence_files": True}
           if args.raster_evidence else {}),
        **({"wrong_hwnd_refused": True, "matched_geometry": True, "size_mismatch_preview_only": True,
            "stop_removed_evidence_files": True} if args.raster_geometry else {}),
        **({"stale_capture_refused": True, "decoy_unchanged": True}
           if not (args.raster_evidence or args.raster_geometry) else {}),
        **({"capture_before_lookup": True, "explicit_recovery": True, "stop_removed_hd_files": True}
           if args.raster_admission else {}),
        **({"found": True, "invoked_once": True, "post_action_window_pixels": True, "stale_action_refused": True}
           if not (args.raster_admission or args.raster_evidence or args.raster_geometry) else {}),
        "clean": True,
        "natural_eof": True,
        "image_sha256": sha,
        **{
            key + "_sha256": digest(getattr(args, key))
            for key in ("host", "bridge", "debugger", "fixture")
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sha", required=True)
    for name in ("host", "bridge", "debugger", "fixture", "root"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--evidence", type=Path)
    branch = parser.add_mutually_exclusive_group()
    branch.add_argument("--raster-admission", action="store_true")
    branch.add_argument("--raster-evidence", action="store_true")
    branch.add_argument("--raster-geometry", action="store_true")
    options = parser.parse_args()
    summary = asyncio.run(qualify(options))
    if options.evidence is not None:
        (options.evidence / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    print("NATIVE_WPF_JOURNEY_PASS", json.dumps(summary), flush=True)
