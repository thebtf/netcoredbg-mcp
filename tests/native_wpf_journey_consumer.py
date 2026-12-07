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


async def tool_call(wire: Wire, name: str, **args) -> dict:
    return await wire.request("tools/call", {"name": name, "arguments": args})


def envelope(result: dict, *, refused: bool = False) -> dict:
    require(not result.get("isError"), f"unexpected MCP error: {result.get('content')}")
    require(
        all(block["type"] == "text" for block in result["content"]),
        "unexpected pixels in non-image result",
    )
    body = result["structuredContent"]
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


def verify_screenshot(result, report, marker, size, artifact_root, encoding, max_width=1568):
    require(not result.get("isError"), "screenshot returned a tool error")
    blocks = result["content"]
    if [block["type"] for block in blocks] != ["image", "text"]:
        raise ValueError(f"missing image/metadata: {result.get('structuredContent')}")
    require(blocks[0]["mimeType"] == "image/webp", "wrong inline MIME type")
    meta = json.loads(blocks[1]["text"])
    inline = base64.b64decode(blocks[0]["data"], validate=True)
    width = min(size[0], max_width)
    dimensions = (width, max(1, size[1] * width // size[0]))
    path = Path(meta["hd_path"])
    require(path.is_absolute() and not path.is_symlink(), "invalid HD file path")
    path = path.resolve(strict=True)
    require(path.is_relative_to(artifact_root) and path.suffix == "." + encoding.lower(),
            "HD file is not retained in the session's artifact root in the requested format")
    hd = path.read_bytes()
    sha = hashlib.sha256(hd).hexdigest()
    require(
        meta["sha256"] == sha
        and meta["preview_sha256"] == hashlib.sha256(inline).hexdigest()
        and meta["process_id"] == report["pid"]
        and meta["hwnd"] == int(report["hwnd"])
        and meta["evidence_grade"] == "preview_only"
        and meta["format"] == encoding.lower()
        and (meta["width"], meta["height"]) == dimensions
        and meta["preview_width"] == width,
        "metadata does not describe this fixture window and the two delivered images",
    )
    verify_pixels(inline, "WEBP", dimensions, marker)
    verify_pixels(hd, encoding, dimensions, marker)
    return sha, path


def window_observation(target: int, cover: int) -> tuple[tuple[int, int], bool]:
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
        return (box.right - box.left, box.bottom - box.top), api.GetAncestor(
            api.WindowFromPoint(center), 2
        ) == cover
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
    wire: Wire, parent: psutil.Process, args: argparse.Namespace, root: Path, seen: set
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
    app = root / "target"
    app.mkdir()
    started = envelope(
        await tool_call(
            wire,
            "start_debug",
            program=str(args.fixture),
            cwd=str(args.fixture.parent),
            env={"PROVIDER_ATTACH_ORACLE_DIR": str(app), "NATIVE_WPF_JOURNEY_ROLE": "target"},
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

        async with asyncio.timeout(8):
            while not measured(original)[1]:
                await asyncio.sleep(0.1)

        async def screenshot(**kwargs):
            return await tool_call(wire, "ui_take_screenshot", **kwargs)

        artifacts = root / "artifacts"
        size, occluded = measured(original)
        require(occluded and 1568 < size[0] < 4096, "fixture must be covered and wider than the default")
        raster_paths = set()
        cases = [({}, "WEBP", 1568), ({"format": "webp", "max_width": 113}, "WEBP", 113),
                 ({"format": "jpeg", "max_width": 320}, "JPEG", 320),
                 ({"format": "png", "max_width": 4096}, "PNG", 4096)]
        for settings, encoding, max_width in cases:
            before, path = verify_screenshot(await screenshot(**settings), original, INITIAL,
                                             size, artifacts, encoding, max_width)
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
        image_sha, path = verify_screenshot(await screenshot(format="png", max_width=4096),
                                            changed, INVOKED, size, artifacts, "PNG", 4096)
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
        envelope(await screenshot(), refused=True)
        require(set(artifacts.rglob("*")) == inventory, "stale screenshot retained a new file")
        watermark = await observation(app)
        fresh = await observation(app, watermark["sequence"] + 1)
        require(
            fresh["hwnd"] == replacement["hwnd"]
            and fresh["invokeCount"] == replacement["invokeCount"],
            "stale invocation changed replacement window",
        )
        rebound = envelope(await tool_call(wire, "ui_find_element", **selector))["data"]
        require(
            rebound.get("found") is True and rebound["automationId"] == ACTION,
            "replacement was not independently selectable",
        )
        _, path = verify_screenshot(await screenshot(format="png", max_width=640), fresh, INITIAL,
                                    measured(fresh)[0], artifacts, "PNG", 640)
        raster_paths.add(path)
        require(all(path.is_file() for path in raster_paths), "HD retention ended before stop")
        stopped = envelope(await tool_call(wire, "stop_debug"))
        require(stopped["state"] == "idle", str(stopped))
        require(not any(path.exists() for path in raster_paths), "stop left retained HD files")
        await asyncio.to_thread(target.wait, 10)
    return image_sha


async def qualify(args: argparse.Namespace) -> dict:
    require_runner(args.sha)
    temp = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
    for key in ("host", "bridge", "fixture", "debugger"):
        path = getattr(args, key).resolve(strict=True)
        require(path.is_relative_to(temp), f"{key} outside runner scratch")
        setattr(args, key, path)
    root = args.root.resolve()
    require(root.is_relative_to(temp), "invalid scratch path")
    root.mkdir()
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
                sha = await fixture_journey(Wire(host), parent, args, root, seen)
        finally:
            host.stdin.close()
            try:
                await asyncio.wait_for(host.wait(), 20)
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
        shutil.rmtree(root)
    require(not root.exists(), "journey scratch remains")
    return {
        "sha": args.sha,
        "legacy_wire": True,
        "found": True,
        "invoked_once": True,
        "post_action_window_pixels": True,
        "stale_action_refused": True,
        "stale_capture_refused": True,
        "decoy_unchanged": True,
        "clean": True,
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
    print(
        "NATIVE_WPF_JOURNEY_PASS", json.dumps(asyncio.run(qualify(parser.parse_args()))), flush=True
    )
