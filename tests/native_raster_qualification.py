"""Observe the installed raster peers on the isolated hosted desktop."""

import argparse
import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path
from zipfile import ZipFile

import psutil

from . import native_installed_pair as pair
from . import native_raster_continuation as continuation
from .installed_python_reference import DIGEST, RELEASE, WHEEL, fetch_wheel, install_reference, release_dependencies
from .installed_reference_consumer import CLIENT, PROTOCOL, Wire, require
from .native_physical_click_consumer import DesktopWitness, require_delivery, require_no_delivery
from .native_raster_receipt import (
    ANNOTATION, CARD, CLICK, PLATFORM, SCREEN, RasterReplay, _check_stage,
    CANDIDATE_CORE, PRIMARY_DISPLAY, REFERENCE_CORE, REMAINING, core_display_key, live_secondary, placed_receiver,
    prepared_display, replay_prepared_raster,
)
from .native_target_binding_consumer import ACTION, bundle_processes, observation, require_runner, unbound_witness
from .native_ui_qualification_pair import BRIDGE, CARD as PREPARED_CARD, PreparedPair, attachment_identity, staged_file
from .native_window_discovery_runner import private_environment
from .native_wpf_journey_consumer import envelope, foreground_observer, next_report, tool_call, window_geometry
from . import native_wpf_journey_consumer as stock_observer

PREVIEW_WIDTH = 217
SCREENSHOT_SOURCE = Path(__file__).resolve().parents[1] / "bridge/Commands/ScreenshotCommands.cs"


async def sample_placed(desktop, directory, original, display, *, marked=False):
    hwnd = int(original["hwnd"])
    sequence = original["sequence"]
    async with asyncio.timeout(10):
        while True:
            report = await observation(directory, sequence)
            sequence = report["sequence"]
            geometry, _ = window_geometry(hwnd, 0)
            if placed_receiver(original, report, geometry, display, marked=marked):
                require(desktop.owner(hwnd) == original["pid"], "placed fixture lost its original HWND")
                return report, geometry


def geometry_admission(geometry, receiver):
    bounds, _, dpi = geometry
    width = bounds["right"] - bounds["left"]
    require(1568 < width <= 4096, f"NCD-036 BLOCKED: default-width sentinel unavailable ({width} physical pixels)")
    require(type(dpi) is int and dpi > 0 and dpi != 96 and receiver["pointer"]["dpi"] == dpi,
            f"NCD-036 BLOCKED: the marked fixture has no independently measured non-unit DPI ({dpi})")


def inventory(root):
    return {path.relative_to(root).as_posix(): pair.sha256(path) for path in root.rglob("*") if path.is_file()}


class Observation:
    def __init__(self, wire, output, artifacts, rows):
        self.wire = wire
        self.output = output
        self.artifacts = artifacts
        self.rows = rows

    async def call(self, stage, tool, arguments, **witness):
        row = {"stage": stage, "requestId": self.wire.next_id, "arguments": arguments, **witness}
        self.rows.append(row)
        return row, await tool_call(self.wire, tool, **arguments)

    async def image(self, stage, tool, arguments, **witness):
        row, result = await self.call(stage, tool, arguments, **witness)
        content = result["content"]
        require(not result.get("isError") and [block["type"] for block in content] == ["image", "text"],
                f"{stage}: installed peer did not return a raster")
        _, text = content
        meta = json.loads(text["text"])
        row["media"] = {}
        for role in ("hd", "raw", "crop"):
            if field := meta.get(role + "_path"):
                path = Path(field).resolve(strict=True)
                require(path.is_relative_to(self.artifacts) and path.is_file(), "retained raster is outside this peer")
                label = f"{stage}-{role}{path.suffix}"
                shutil.copyfile(path, self.output / label)
                row["media"][role] = label
        return row, meta

    async def stop(self, target):
        row, result = await self.call("stop", "stop_debug", {}, filesBefore=inventory(self.artifacts))
        require(envelope(result)["state"] == "idle", "stop_debug did not retire the session")
        await asyncio.to_thread(target.wait, 10)
        row.update(filesAfter=list(inventory(self.artifacts)), survivors=[])
        require(not row["filesAfter"], "stop_debug left owned files")


async def scenario(wire, process, fixture, adapter, root, output, artifacts, rows, reference, trace, display):
    record = Observation(wire, output, artifacts, rows)
    await wire.request("initialize", {"protocolVersion": PROTOCOL, "clientInfo": CLIENT, "capabilities": {}})
    await wire.send(method="notifications/initialized", params={})
    tools, _, _ = await wire.catalog("tools/list", "tools", "name")
    require({SCREEN, ANNOTATION, CLICK} <= tools.keys(), "installed raster tools are missing")
    app = root / "target"
    app.mkdir()
    settings = {"NATIVE_WPF_JOURNEY_ANNOTATIONS": "1", "NATIVE_WPF_JOURNEY_ANNOTATION_CLICK": "1"}
    require((display is None) == (trace is not None), "expected the attested display only for the core scenario")
    if display is not None:
        settings["NATIVE_DISCOVERY_MIXED_DPI"] = "1"
    started = envelope(await tool_call(wire, "start_debug", program=str(fixture), cwd=str(fixture.parent),
        pre_build=False, stop_at_entry=False, stealth_mode=False, env={**settings,
        "PROVIDER_ATTACH_ORACLE_DIR": str(app), "NATIVE_WPF_JOURNEY_ROLE": "target",
        "NATIVE_WPF_JOURNEY_WIDE": "0"}))
    require(started["data"]["success"] is True, "installed peer did not launch the fixture")
    first = await observation(app)
    target = psutil.Process(first["pid"])
    children = process.children(recursive=True)
    require(target in children and any(Path(p.exe()) == adapter for p in children if p.is_running()),
            "fixture or stock adapter is not owned by the MCP peer")
    hwnd = int(first["hwnd"])
    cover_root = root / "cover"
    async with unbound_witness(fixture, cover_root, role="cover", env=settings) as cover:
        cover_hwnd = int(cover["hwnd"])
        require(hwnd != cover_hwnd and target.pid != cover["pid"], "cover is not independent")
        with DesktopWitness() as desktop:
            original, original_cover = first, cover
            placement = {}
            if display is not None:
                left, top = ((192, 240) if reference else
                             (display["bounds"]["left"] + 160, display["bounds"]["top"] + 160))
                desktop.place(hwnd, target.pid, left, top, 0)
                first, observed_geometry = await sample_placed(desktop, app, original, display, marked=True)
                box = observed_geometry[0]
            else:
                box = window_geometry(hwnd, cover_hwnd)[0][0]
            cover_left = box["left"] if reference else (box["left"] + box["right"]) // 2 - 5
            desktop.place(cover_hwnd, cover["pid"], cover_left, box["top"], -1)
            if display is not None:
                cover, cover_geometry = await sample_placed(desktop, cover_root, original_cover, display)
                placement = {"originalWindow": original, "originalCover": original_cover,
                             core_display_key(reference): display, "coverGeometry": cover_geometry}
            geometry, covered = window_geometry(hwnd, cover_hwnd)
            actual = {"window": first, "geometry": geometry, "covered": covered}
            rows.append({"stage": "initial", **actual, "cover": cover, **placement})
            if display is not None:
                require(placed_receiver(original, first, geometry, display, marked=True),
                        "original marked fixture moved off its attested display")
            if trace is not None:
                observed = inventory(artifacts)
                target_before, foreign_before = await asyncio.gather(observation(app), observation(cover_root))
                before = desktop.foreground()
                with foreground_observer() as events:
                    row, result = await record.call("unknown-affinity", SCREEN,
                        {"evidence": True, "compositor_fallback": True}, **actual)
                error = envelope(result, refused=True)
                target_after, foreign_after = await asyncio.gather(
                    observation(app, target_before["sequence"]), observation(cover_root, foreign_before["sequence"]))
                attempts = trace.read_text(encoding="utf-8").splitlines()
                shutil.copyfile(trace, output / "controlled-affinity.log")
                require(attempts == ["policy-unknown"] and "policy" in error["error"].lower()
                        and not events and before == desktop.foreground() and observed == inventory(artifacts),
                        "controlled unknown affinity did not refuse before capture without files or foreground change")
                row.update(affinityReadSucceeded=False, nativeAttempts=attempts[1:], filesBefore=observed,
                           filesAfter=inventory(artifacts), foregroundBefore=before,
                           foregroundAfter=desktop.foreground(), foregroundEvents=events,
                           before=target_before, after=target_after, foreignBefore=foreign_before, foreignAfter=foreign_after)
                await record.stop(target)
                return

            require(covered, "NCD-036 BLOCKED: the owned witness did not cover the target center")
            if not reference:
                geometry_admission(geometry, first)
            stages = [
                ("omitted-width", {}),
                ("narrow", {"format": "webp", "max_width": 113}),
                ("jpeg", {"format": "jpeg", "max_width": 320}),
                ("png", {"format": "png", "max_width": 4096}),
                ("raw-with-null-crop", dict(evidence=True, max_width=PREVIEW_WIDTH,
                    crop_x=None, crop_y=None, crop_width=None, crop_height=None)),
            ]
            width = geometry[0]["right"] - geometry[0]["left"]
            height = geometry[0]["bottom"] - geometry[0]["top"]
            crop = dict(evidence=True, format="unknown-format", max_width=PREVIEW_WIDTH,
                        crop_x=width // 2 - 14, crop_y=height // 2 - 9, crop_width=29, crop_height=19)
            strict = dict(evidence=True, format="jpeg", max_width=PREVIEW_WIDTH, expected_hwnd=hwnd,
                          expected_physical_width=width, expected_physical_height=height)
            stages.extend((("raw-and-crop", crop), ("matched-geometry", strict)))
            for stage, arguments in stages:
                await record.image(stage, SCREEN, arguments, **actual)
                require(window_geometry(hwnd, cover_hwnd) == (geometry, True), f"{stage}: original geometry changed")
            before = inventory(artifacts)
            wrong, result = await record.call("wrong-hwnd", SCREEN, dict(strict, expected_hwnd=cover_hwnd),
                                               **actual, filesBefore=before)
            envelope(result, refused=True)
            wrong["filesAfter"] = inventory(artifacts)
            mismatch, _ = await record.image("size-only-mismatch-outside-crop", SCREEN, dict(strict,
                expected_physical_width=width + 19, expected_physical_height=height + 11,
                crop_x=width, crop_y=0, crop_width=1, crop_height=1), **actual, filesBefore=before)
            mismatch["filesAfter"] = inventory(artifacts)
            require(before == wrong["filesAfter"] == mismatch["filesAfter"], "geometry mismatch changed retained files")
            if not reference:
                _, printed = await record.image("opt-in-printwindow", SCREEN,
                    dict(evidence=True, format="png", compositor_fallback=True), **actual)
                hd = Path(printed["hd_path"]).resolve(strict=True)
                committed = hd.parent
                require(committed != artifacts and committed.is_relative_to(artifacts), "unexpected publication directory")
                held = committed.with_name("held-raster-publication")
                before = inventory(artifacts)
                committed.rename(held)
                try:
                    failure, result = await record.call("failed-cohort-publication", SCREEN, crop,
                                                        **actual, filesBefore=before)
                    require("retain" in envelope(result, refused=True)["error"], "did not observe retained publication failure")
                finally:
                    held.rename(committed)
                failure.update(publicationFailureObserved=True, filesAfter=inventory(artifacts))
                require(before == failure["filesAfter"], "failed publication changed retained files")

            await record.image("compact-default", ANNOTATION, {}, **actual)
            await record.image("root-only", ANNOTATION, dict(compact=False, interactive_only=False, max_depth=0), **actual)
            options = dict(compact=False, interactive_only=True, max_depth=3, format="png", max_width=PREVIEW_WIDTH)
            _, index = await record.image("full-reduced", ANNOTATION, options, **actual)
            (mark,) = [item for item in index["elements"] if item["automationId"] == ACTION]
            rect = first["annotationGeometry"]["button"]
            point = {axis: (rect[low] + rect[high]) // 2 for axis, low, high in
                     (("x", "left", "right"), ("y", "top", "bottom"))}

            async def click(stage, arguments, annotation, *, refused=False):
                before, foreign = await asyncio.gather(observation(app), observation(cover_root))
                retained, foreground = inventory(artifacts), desktop.foreground()
                client, dpi = desktop.local(hwnd, point)
                origin = [point["x"] - client[0], point["y"] - client[1]]
                current_geometry = window_geometry(hwnd, cover_hwnd)[0]
                cover_geometry = window_geometry(cover_hwnd, hwnd)[0]
                require(current_geometry == geometry and dpi == geometry[2]
                        and placed_receiver(original, before, current_geometry, display, marked=True)
                        and placed_receiver(original_cover, foreign, cover_geometry, display),
                        "annotation click did not retain both measured receivers on its attested display")
                overlay_case = stage == "same-bounds-different-receiver"
                hits = {}
                if not refused or overlay_case:
                    require(before["annotationGeometry"]["button"] == rect, "published receiver rectangle moved")
                    hit = desktop.hit(point)
                    require(hit == (hwnd, target.pid) and not desktop.left_down(),
                            "annotated point is not exclusively owned by the fixture")
                    if overlay_case:
                        hits["hitBefore"] = list(hit)
                row, reply = await record.call(stage, CLICK, arguments, annotationStage=annotation,
                    before=before, foreignBefore=foreign, foregroundBefore=foreground, filesBefore=retained,
                    clientOrigin=origin, coverGeometry=cover_geometry, **hits)
                current, other = await asyncio.gather(observation(app, before["sequence"]), observation(cover_root, foreign["sequence"]))
                current, other = await asyncio.gather(observation(app, current["sequence"]), observation(cover_root, other["sequence"]))
                row.update(after=current, foreignAfter=other, foregroundAfter=desktop.foreground(), filesAfter=inventory(artifacts))
                require(window_geometry(hwnd, cover_hwnd)[0] == geometry
                        and window_geometry(cover_hwnd, hwnd)[0] == cover_geometry
                        and placed_receiver(original, current, geometry, display, marked=True)
                        and placed_receiver(original_cover, other, cover_geometry, display),
                        "annotation click changed the witnessed window placement or lifetime")
                response = envelope(reply, refused=refused)
                if overlay_case:
                    hit = desktop.hit(point)
                    require(hit == (hwnd, target.pid) and "receiver changed" in response["error"].lower(),
                            "same-window overlay was not the reason for refusal")
                    row["hitAfter"] = list(hit)
                require(retained == row["filesAfter"], "click changed retained files")
                require_no_delivery(foreign["pointer"], other["pointer"])
                if refused:
                    require_no_delivery(before["pointer"], current["pointer"])
                elif not reference:
                    row["signedPair"] = require_delivery(before["pointer"], current["pointer"], point, client=client, dpi=dpi)

            await click("missing-number", {"element_id": max(item["id"] for item in index["elements"]) + 1}, "full-reduced", refused=True)
            _, refreshed = await record.image("explicit-index", ANNOTATION, options, **actual)
            (fresh_mark,) = [item for item in refreshed["elements"] if item["automationId"] == ACTION]
            cover_origin = desktop.location(cover_hwnd)
            clear_cover = ((cover_origin[0], display["bounds"]["top"]) if reference
                           else (point["x"] + 35, cover_origin[1]))
            if not reference:
                await click("explicit-stale-generation", dict(element_id=fresh_mark["id"], generation=index["generation"]),
                            "explicit-index", refused=True)
                desktop.place(cover_hwnd, cover["pid"], *clear_cover, -1)
                overlay = app / "overlay.request"
                overlay.touch()
                try:
                    await next_report(app, lambda row: row["annotationOverlayReceivesCenter"])
                    await click("same-bounds-different-receiver", dict(element_id=fresh_mark["id"], generation=refreshed["generation"]),
                                "explicit-index", refused=True)
                finally:
                    overlay.unlink()
                    desktop.place(cover_hwnd, cover["pid"], *cover_origin, -1)
                await next_report(app, lambda row: row["annotationOverlay"] is None)
            desktop.place(cover_hwnd, cover["pid"], *clear_cover, -1)
            await click("click-explicit-generation", dict(element_id=fresh_mark["id"], generation=refreshed["generation"]), "explicit-index")
            desktop.place(cover_hwnd, cover["pid"], *cover_origin, -1)
            require(window_geometry(hwnd, cover_hwnd) == (geometry, True), "cover was not restored")
            _, published = await record.image("published-index", ANNOTATION, options, **actual)
            (published_mark,) = [item for item in published["elements"] if item["automationId"] == ACTION]
            desktop.place(cover_hwnd, cover["pid"], *clear_cover, -1)
            await click("click-published-mark", {"element_id": published_mark["id"]}, "published-index")
            if not reference:
                (app / "move-annotation.request").touch()
                await next_report(app, lambda row: row["annotationGeometry"]["button"] != rect)
                await click("moved-mark", dict(element_id=published_mark["id"], generation=published["generation"]),
                            "published-index", refused=True)
                await record.image("empty-index", ANNOTATION, dict(compact=False, max_depth=0), **actual)
                await click("no-marks", {"element_id": 1}, "empty-index", refused=True)
                (app / "replace.request").touch()
                replacement = await next_report(app, lambda row: int(row["hwnd"]) != hwnd)
                stale, result = await record.call("stale-root", ANNOTATION, {}, **actual, replacement=replacement,
                                                   filesBefore=inventory(artifacts))
                envelope(result, refused=True)
                stale["filesAfter"] = inventory(artifacts)
            await record.stop(target)


async def observe(entry, bridge, adapter, fixture, root, output, identity, *, reference=False, controlled=False,
                  display=None, runtime=None):
    root.mkdir()
    output.mkdir(parents=True)
    artifacts = root / "artifacts"
    artifacts.mkdir()
    home = root / "home"
    home.mkdir()
    env = (pair.environment(home, entry, adapter) if runtime is None
           else private_environment(home, entry, adapter, None, runtime))
    if runtime is not None and not reference:
        pair.require_no_python(env)
    env.update(FLAUI_BRIDGE_PATH=str(bridge), NETCOREDBG_MCP_ARTIFACT_ROOT=str(artifacts))
    if reference:
        env.update(TEMP=str(artifacts), TMP=str(artifacts), TMPDIR=str(artifacts))
    trace = None
    if controlled:
        trace = root / "controlled-affinity.log"
        env.update(NETCOREDBG_TEST_COMPOSITOR_MODE="unknown", NETCOREDBG_TYPED_BITBLT_TRACE_FILE=str(trace),
                   NETCOREDBG_TYPED_BITBLT_SOURCE_SHA256=pair.sha256(SCREENSHOT_SOURCE))
    frames, rows = [], []
    watched = {entry, bridge, adapter, fixture.with_suffix(".exe")}
    if runtime is not None:
        watched.add(runtime)
    require(not bundle_processes(watched), "installed observer processes already exist")
    args = [str(entry), "--project", str(root)] if reference else [str(entry), "--legacy-compat"]
    with (output / "host.stderr").open("xb") as log:
        host = await asyncio.create_subprocess_exec(*args, cwd=root, env=env, stderr=log,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, limit=8 * 1024 * 1024,
            creationflags=subprocess.CREATE_NO_WINDOW)
        process = psutil.Process(host.pid)
        children = set()
        try:
            async with asyncio.timeout(150):
                await scenario(Wire(host, frames=frames), process, fixture, adapter, root, output, artifacts, rows,
                               reference, trace, display)
        finally:
            try:
                children.update(process.children(recursive=True))
                host.stdin.close()
                try:
                    async with asyncio.timeout(20):
                        tail = await host.stdout.read()
                        await host.wait()
                except TimeoutError:
                    host.kill()
                    await host.wait()
                    raise
                _, alive = await asyncio.to_thread(psutil.wait_procs, list(children), timeout=10)
                require(host.returncode == 0 and not tail and not alive and not bundle_processes(watched),
                        "installed peer did not drain naturally")
            finally:
                pair.save(output / "frames.json", frames)
                pair.save(output / "captures.json", rows)
    if trace is not None:
        witness = trace.with_suffix(".log.identity.json")
        claimed = json.loads(witness.read_bytes())
        require(claimed["source_identity"] == env["NETCOREDBG_TYPED_BITBLT_SOURCE_SHA256"]
                and claimed["bridge_assembly"]["sha256"] == pair.sha256(bridge.with_name("FlaUIBridge.dll"))
                and claimed["host_assembly"]["sha256"] == pair.sha256(bridge.with_suffix(".dll")),
                "controlled affinity transport is not the observed test assembly")
        shutil.copyfile(witness, output / witness.name)
    pair.save(output / "summary.json", {**identity, "sha": identity["sourceSha"], "natural_eof": True,
        "host_sha256": pair.sha256(entry), "bridge_sha256": pair.sha256(bridge), "controlledTransport": controlled,
        "processExit": {"pid": host.pid, "exitCode": host.returncode, "tailBytes": len(tail),
                        "survivors": [child.pid for child in alive]}})


def publish(checkout, project, target, config="Debug", *properties):
    pair.command(["dotnet", "publish", str(project), "-c", config, "-o", str(target), *properties],
                 checkout, pair.BUILD_TIMEOUT)


def capture_journeys(work, output, files, identity, display, *, lease=None):
    def run(operation, *args, **kwargs):
        if lease is None:
            return asyncio.run(operation(*args, **kwargs))
        return asyncio.run(lease.capture(operation, *args, **kwargs))

    plans = {"candidate": {}, "reference": {}}
    native, bridge, adapter, fixture = (files[name] for name in ("host", "bridge", "adapter", "fixture"))
    controlled = files["controlled"]
    runtime = files.get("runtime")

    def confirm(side, journey, stages):
        directory = output / side / journey
        replay = RasterReplay(lambda name: (directory / name).read_bytes(), reference=side == "reference")
        if journey == "core":
            expected_display = PRIMARY_DISPLAY if side == "reference" else display
            require(replay.core_display() == expected_display, "core did not use its attested display")
        replay.cleanup(expect_retained=journey not in ("affinity", "protected"))
        for stage in stages:
            _check_stage(replay, stage)
        plans[side][journey] = list(stages)

    if display is not None:
        # The wheel virtualizes coordinates at non-unit DPI; compare on the measured 96-DPI primary.
        run(observe, files["reference"], files["frozenBridge"], adapter, fixture, work / "reference-core",
            output / "reference/core", identity, reference=True, display=PRIMARY_DISPLAY, runtime=runtime)
        confirm("reference", "core", REFERENCE_CORE)
        run(observe, native, bridge, adapter, fixture, work / "candidate-core", output / "candidate/core",
            identity, display=display, runtime=runtime)
        confirm("candidate", "core", CANDIDATE_CORE)

    run(observe, native, controlled, adapter, fixture, work / "candidate-affinity",
        output / "candidate/affinity", identity, controlled=True, runtime=runtime)
    confirm("candidate", "affinity", REMAINING["affinity"])

    for journey, supplied_bridge, compositor in (
        ("protected", bridge, "protected"),
        ("stock-compositor", bridge, "stock"),
        ("typed-bitblt", controlled, None),
    ):
        directory = output / "candidate" / journey
        args = argparse.Namespace(sha=identity["sourceSha"], host=native, bridge=supplied_bridge,
            debugger=adapter, fixture=fixture, calibration_fixture=files["calibration"], root=work / journey,
            evidence=directory, raster_compositor=compositor, raster_bitblt_diagnostic=compositor is None,
            raster_admission=False, raster_evidence=False, raster_geometry=False,
            raster_annotations=False, raster_annotated_click=False, fixture_runtime=runtime,
            exact_protected=runtime is not None)
        if runtime is not None:
            args.peer_environment = private_environment(args.root, native, adapter, None, runtime)
            pair.require_no_python(args.peer_environment)
        summary = run(stock_observer.qualify, args)
        pair.save(directory / "summary.json", {**identity, **summary, "controlledTransport": compositor is None})
        confirm("candidate", journey, REMAINING[journey])
    pair.save(output / "journeys.json", plans)


def capture_prepared_raster(prepared: PreparedPair, debugger: Path, output: Path, *,
                            controlled: Path, calibration: Path, lease) -> dict:
    """Replay one installed pair, with original frames and pixels under output/raw.

    Require prepared fixtures 'wpf' (ProviderAttachFixture) and 'calibration'
    (WpfSmokeApp), a staged stock debugger and TypedBitBltFallbackBridgeHost.exe
    with its companion assemblies. `lease` holds the live controller's native pair.
    """
    stamp = {key: prepared.boundary[key] for key in (
        "card", "platform", "sourceSha", "runnerImage", "runId", "attempt", "jobId",
    )}
    require((stamp["card"], stamp["platform"]) == (PREPARED_CARD, PLATFORM), "wrong prepared raster qualification")
    require_runner(stamp["sourceSha"])
    require(os.environ.get("GITHUB_JOB") == "parity" and os.environ.get("PARITY_CARD") == PREPARED_CARD
            and os.environ.get("PARITY_MODE") == "qualification"
            and os.environ.get("GITHUB_RUN_ID") == str(stamp["runId"])
            and os.environ.get("GITHUB_RUN_ATTEMPT") == str(stamp["attempt"])
            and os.environ.get("PARITY_JOB_ID") == str(stamp["jobId"]), "wrong live raster qualification")
    scratch = prepared.scratch
    output = output.resolve()
    require(output != scratch and output.is_relative_to(scratch), "raster evidence outside run scratch")
    displays = lease.pair
    display = prepared_display(displays)
    primary, members = prepared.primary, prepared.identity["members"]
    attached = attachment_identity(primary.root, members)
    require(primary.bridge is not None and attached["host"] == str(primary.host)
            and attached["bridge"] == str(primary.bridge), "raster candidate differs from the prepared primary")

    verified = {}

    def checked(path, digest, label):
        file = staged_file(Path(path), scratch, label)
        require(pair.sha256(file) == digest, f"prepared {label} changed")
        verified[file] = digest
        return file

    def fixture(key, name):
        record = prepared.fixtures[key]
        dll = checked(record["dll"], record["dllSha256"], f"{key} fixture DLL")
        exe = checked(record["exe"], record["exeSha256"], f"{key} fixture apphost")
        require(dll.name == name and exe == dll.with_suffix(".exe"), f"wrong prepared {key} fixture")
        return dll, exe

    receiver, receiver_exe = fixture("wpf", "ProviderAttachFixture.dll")
    calibration_dll, calibration_exe = fixture("calibration", "WpfSmokeApp.dll")
    require(staged_file(calibration, scratch, "calibration argument") == calibration_dll,
            "calibration argument differs from the prepared fixture")
    controlled = staged_file(controlled, scratch, "controlled raster bridge")
    debugger = staged_file(debugger, scratch, "stock debugger")
    require(controlled.name == "TypedBitBltFallbackBridgeHost.exe" and debugger.name == pair.STOCK[PLATFORM][2],
            "wrong staged raster bridge or debugger executable")
    require(prepared.wheel["sha256"] == DIGEST and prepared.reference_bridge["sha256"] != members[BRIDGE],
            "wrong frozen raster reference")
    files = {
        "package": checked(prepared.package, prepared.identity["packageSha256"], "candidate ZIP"),
        "host": primary.host,
        "bridge": primary.bridge,
        "adapter": debugger,
        "fixture": receiver,
        "fixtureHost": receiver_exe,
        "controlled": controlled,
        "controlledHostAssembly": staged_file(controlled.with_suffix(".dll"), scratch, "controlled host assembly"),
        "controlledBridgeAssembly": staged_file(controlled.with_name("FlaUIBridge.dll"), scratch, "controlled bridge assembly"),
        "calibration": calibration_dll,
        "calibrationHost": calibration_exe,
        "runtime": checked(prepared.fixture_runtime, prepared.record["fixtureRuntime"]["sha256"], "fixture runtime"),
        "wheel": checked(prepared.wheel["path"], DIGEST, "frozen wheel"),
        "reference": checked(prepared.wheel["entry"], prepared.wheel["entrySha256"], "frozen entry"),
        "frozenBridge": checked(prepared.reference_bridge["path"], prepared.reference_bridge["sha256"], "frozen bridge"),
    }
    verified.update({primary.host: attached["hostSha256"], primary.bridge: members[BRIDGE]})
    inputs = {name: {"path": str(path), "sha256": verified[path] if path in verified else pair.sha256(path)}
              for name, path in files.items()}
    require(inputs["controlled"]["sha256"] not in (members[BRIDGE], inputs["frozenBridge"]["sha256"]),
            "controlled raster bridge is not independent of the stock bridges")
    identity = {**stamp, "inputs": inputs, "packageSha256": prepared.identity["packageSha256"],
                "hostSha256": attached["hostSha256"], "bridgeSha256": members[BRIDGE], "wheelSha256": DIGEST,
                "controlledSourceSha256": pair.sha256(SCREENSHOT_SOURCE)}
    raw = output / "raw"
    raw.mkdir(parents=True)
    work = prepared.work / "raster"
    work.mkdir()
    pair.save(raw / "identity.json", identity)
    pair.save(raw / "displays.json", list(displays))
    capture_journeys(work, raw, files, identity, display, lease=lease)
    return replay_prepared_raster(output, identity, displays)


def hosted_job(root, job):
    checkout = Path(__file__).resolve().parents[1]
    source, run, attempt = os.environ["GITHUB_SHA"], int(os.environ["GITHUB_RUN_ID"]), int(os.environ["GITHUB_RUN_ATTEMPT"])
    require_runner(source)
    pair.admission(CARD, PLATFORM, checkout, source, run_id=run, attempt=attempt, owned_children=0)
    require(job > 0 and os.environ.get("RASTER_JOB_ID") == str(job)
            and root.resolve() == pair.owned_scratch("036-raster", PLATFORM, run, attempt), "wrong hosted job or scratch")
    return checkout, dict(card=CARD, platform=PLATFORM, sourceSha=source, runId=run, attempt=attempt, jobId=job)


def prepared_inputs(root, digests):
    work = root / "work"
    native = work / "installed-native" / pair.HOSTS[PLATFORM]
    controlled = work / "controlled/TypedBitBltFallbackBridgeHost.exe"
    adapter_name = pair.STOCK[PLATFORM][2]
    adapters = tuple((work / "stock").rglob(adapter_name))
    require(len(adapters) == 1, "expected exactly one prepared stock adapter")
    files = {
        "package": root / "packages" / f"netcoredbg-mcp-native-{PLATFORM}.zip",
        "host": native,
        "bridge": native.parent / "bridge/FlaUIBridge.exe",
        "adapter": adapters[0],
        "fixture": work / "fixture/ProviderAttachFixture.dll",
        "wheel": work / WHEEL,
        "reference": work / "installed-reference/env/Scripts/netcoredbg-mcp.exe",
        "frozenBridge": work / "frozen-bridge/FlaUIBridge.exe",
        "controlled": controlled,
        "controlledHostAssembly": controlled.with_suffix(".dll"),
        "controlledBridgeAssembly": controlled.with_name("FlaUIBridge.dll"),
        "calibration": work / "calibration/WpfSmokeApp.dll",
    }
    require(all(path.is_file() and path.resolve() == path for path in files.values()),
            "missing or relocated prepared raster input")
    observed = {name: pair.sha256(path) for name, path in files.items()}
    require(observed["wheel"] == DIGEST, "wrong frozen wheel")
    if digests is not None:
        require(observed == digests, "prepared raster inputs changed")
    return files, observed


def prepare_candidate_fixtures(checkout, work):
    adapter = pair.stock_adapter(PLATFORM, work)
    publish(checkout, "tests/fixtures/ProviderAttachFixture/ProviderAttachFixture.csproj", work / "fixture")
    pair.command(["dotnet", "build", "tests/fixtures/TypedBitBltFallbackBridgeHost/TypedBitBltFallbackBridgeHost.csproj",
                  "-c", "Release", "-p:BridgeTestHost=true", "-o", str(work / "controlled")], checkout, pair.BUILD_TIMEOUT)
    publish(checkout, "tests/fixtures/WpfSmokeApp/WpfSmokeApp.csproj", work / "calibration")
    return {"adapter": adapter, "fixture": work / "fixture/ProviderAttachFixture.dll",
            "controlled": work / "controlled/TypedBitBltFallbackBridgeHost.exe",
            "calibration": work / "calibration/WpfSmokeApp.dll"}


def prepare(root, job):
    checkout, stamp = hosted_job(root, job)
    require(not os.environ.get("NCD031_LIVE_TOPOLOGY"), "prepare raster inputs before changing the display")
    work = root / "work"
    root.mkdir()
    work.mkdir()
    packages = root / "packages"
    packages.mkdir()
    built = pair.build(PLATFORM, checkout, work)
    package = built.rename(packages / built.name)
    pair.unpack(package, work / "installed-native", pair.HOSTS[PLATFORM])
    prepare_candidate_fixtures(checkout, work)
    wheel = fetch_wheel(work)
    install_reference(work / "installed-reference", wheel, release_dependencies(work))
    archive = work / "frozen-bridge.zip"
    pair.command(["git", "archive", "--format=zip", f"--output={archive}", RELEASE, "bridge"], checkout, 60)
    with ZipFile(archive) as exported:
        exported.extractall(work / "released-source")
    publish(checkout, work / "released-source/bridge/FlaUIBridge.csproj", work / "frozen-bridge", "Release")
    _, digests = prepared_inputs(root, None)
    pair.save(work / "prepared.json", {"job": stamp, "sha256": digests})


def load_prepared(root, stamp):
    manifest = json.loads((root / "work/prepared.json").read_bytes())
    require(manifest["job"] == stamp and isinstance(manifest["sha256"], dict),
            "raster preparation belongs to a different hosted job or lacks input digests")
    return prepared_inputs(root, manifest["sha256"])


def capture(root, job):
    _, stamp = hosted_job(root, job)
    active_topology = os.environ.get("NCD031_LIVE_TOPOLOGY", "")
    display = live_secondary(active_topology)
    files, digests = load_prepared(root, stamp)
    identity = {**stamp, **{f"{name}Sha256": digests[name] for name in ("package", "host", "bridge", "wheel")}}
    output = root / "evidence"
    pair.save(output / "identity.json", identity)
    with (output / "active-topology.json").open("x", encoding="utf-8") as handle:
        handle.write(active_topology)
    capture_journeys(root / "work", output, files, identity, display)


def remaining_job(root, job):
    checkout, stamp = hosted_job(root, job)
    require(os.environ.get("RASTER_SCOPE") == "raster-remaining" and stamp["attempt"] == 1
            and not os.environ.get("NCD031_LIVE_TOPOLOGY"), "remaining-only route requires its isolated first attempt")
    continuation.verify_harness(checkout, stamp["sourceSha"])
    return checkout, stamp


def fetch_originals(root, job):
    remaining_job(root, job)
    root.mkdir()
    continuation.fetch_original(root / continuation.ORIGINAL, "core")
    continuation.fetch_original(root / "original-package.zip", "package")


def capture_remaining(root, job):
    checkout, stamp = remaining_job(root, job)
    packages, work, output = (root / name for name in ("packages", "work", "evidence"))
    for directory in (packages, work, output):
        directory.mkdir()
    core = root / continuation.ORIGINAL
    package = packages / continuation.PACKAGE
    old = continuation.transfer_original_package(root / "original-package.zip", core, package)
    host = pair.unpack(package, work / "installed-native", pair.HOSTS[PLATFORM])
    bridge = host.parent / "bridge/FlaUIBridge.exe"
    require(pair.sha256(host) == old["hostSha256"] and pair.sha256(bridge) == old["bridgeSha256"],
            "installed host and stock bridge differ from the verified core package")
    files = {"host": host, "bridge": bridge, **prepare_candidate_fixtures(checkout, work)}
    identity = {**stamp, **{key: old[key] for key in ("packageSha256", "hostSha256", "bridgeSha256", "wheelSha256")}}
    pair.save(output / "identity.json", identity)
    core.rename(output / core.name)
    capture_journeys(work, output, files, identity, None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = {"prepare": prepare, "capture": capture, "fetch-originals": fetch_originals,
                "capture-remaining": capture_remaining}
    parser.add_argument("phase", choices=tuple(commands))
    parser.add_argument("root", type=Path)
    parser.add_argument("job", type=int)
    args = parser.parse_args()
    commands[args.phase](args.root.resolve(), args.job)
