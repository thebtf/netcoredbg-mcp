"""Replay NCD-036 raster witnesses and build the two-phase hosted receipt.

The producer writes identity.json before launch and journeys.json with the
candidate/reference journey directories and their stage names. Each directory
keeps the original frames.json, captures.json, summary.json, and retained media.
Media locators are archive basenames; the HD/crop paths in MCP replies are
runner paths and must never be opened by replay.

Capture mode creates trace indexes before upload. Receipt mode reconstructs
those indexes and includes the two actual CI upload digests. Both modes require
the final guest display receipt from the same job. Diagnostic ZIPs
can be read by RasterReplay, but have no exact-run qualification identity.
"""

import argparse
import base64
import hashlib
import io
import json
import os
import re
from pathlib import Path, PurePosixPath, PureWindowsPath
from zipfile import ZipFile

from PIL import Image

from . import native_raster_continuation as continuation
from .installed_python_reference import DIGEST, REFERENCE
from .installed_reference_consumer import require
from .native_installed_pair import HOSTS, save, sha256, stream_sha256
from .native_physical_click_consumer import button_packets, require_delivery, require_no_delivery
from .native_wpf_journey_consumer import ACTION, INITIAL, INVOKED, envelope, verify_annotation_pixels, verify_pixels, verify_target_comparison

CARD = "NCD-036"
PLATFORM = "windows-x64"
PRIMARY_DISPLAY = {"bounds": {"left": 0, "top": 0, "right": 1024, "bottom": 768}, "dpi": 96}
SCREEN = "ui_take_screenshot"
ANNOTATION = "ui_take_annotated_screenshot"
CLICK = "ui_click_annotated"
PROFILE_CALLS = {
    SCREEN: ("omitted-width", "narrow", "jpeg", "png", "raw-with-null-crop", "raw-and-crop", "matched-geometry"),
    ANNOTATION: ("compact-default", "full-reduced", "root-only"),
    CLICK: ("click-published-mark", "click-explicit-generation"),
}
CASES = {
    "AC-036-1": tuple(stage for stages in PROFILE_CALLS.values() for stage in stages),
    "AC-036-2": ("wrong-hwnd", "size-only-mismatch-outside-crop", "stale-root", "protected-affinity",
                 "unknown-affinity", "failed-cohort-publication", "stock-compositor-frame",
                 "prior-observation-typed-bitblt", "opt-in-compositor-never-bitblt", "opt-in-printwindow",
                 "no-marks", "missing-number",
                 "explicit-stale-generation", "same-bounds-different-receiver", "moved-mark"),
}
PAIRED_NEGATIVES = ("wrong-hwnd", "size-only-mismatch-outside-crop", "missing-number")
REFERENCE_CORE = CASES["AC-036-1"] + PAIRED_NEGATIVES
CANDIDATE_CORE = (*REFERENCE_CORE, "opt-in-printwindow", "failed-cohort-publication", "no-marks",
                  "explicit-stale-generation", "same-bounds-different-receiver", "moved-mark", "stale-root")
REMAINING = {
    "affinity": ("unknown-affinity",),
    "protected": ("protected-affinity",),
    "stock-compositor": ("stock-compositor-frame",),
    "typed-bitblt": ("prior-observation-typed-bitblt", "opt-in-compositor-never-bitblt"),
}


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _dimensions(bounds):
    return bounds["right"] - bounds["left"], bounds["bottom"] - bounds["top"]


def _origin(report):
    return int(report["hwnd"]), report["pid"], report["processStartTicks"]


def live_secondary(raw):
    require(raw, "NCD-036 BLOCKED: no independently attested NCD031_LIVE_TOPOLOGY")
    return _secondary(json.loads(raw))


def _secondary(pair):
    require(isinstance(pair, list) and len(pair) == 2, "expected the attested primary and secondary pair")
    for row in pair:
        require(isinstance(row, dict) and isinstance(row.get("Name"), str) and bool(row["Name"])
                and all(type(row.get(key)) is int for key in ("Left", "Top", "Right", "Bottom", "Dpi"))
                and "ObserverError" in row and row["ObserverError"] is None
                and "ObserverCloseError" in row and row["ObserverCloseError"] is None,
                "invalid display attestation")
    primary, secondary = pair
    require(primary.get("Primary") is True and secondary.get("Primary") is False and primary["Name"] != secondary["Name"]
            and tuple(primary[k] for k in ("Left", "Top", "Right", "Bottom", "Dpi")) == (0, 0, 1024, 768, 96),
            "expected the unchanged 1024x768 primary at 96 DPI")
    left, top, right, bottom, dpi = (secondary[key] for key in ("Left", "Top", "Right", "Bottom", "Dpi"))
    require((right - left, bottom - top, dpi) == (3840, 2160, 288)
            and (left >= 1024 or right <= 0 or top >= 768 or bottom <= 0),
            "expected the distinct offset 3840x2160 secondary at 288 DPI")
    return {"bounds": dict(left=left, top=top, right=right, bottom=bottom), "dpi": dpi}


def core_display_key(reference):
    return "primaryDisplay" if reference else "secondaryDisplay"


def contains(bounds, rectangle):
    return (bounds["left"] <= rectangle["left"] < rectangle["right"] <= bounds["right"]
            and bounds["top"] <= rectangle["top"] < rectangle["bottom"] <= bounds["bottom"])


def placed_receiver(original, report, geometry, display, *, marked=False):
    bounds, _, dpi = geometry
    pointer = report["pointer"]
    return (_origin(original) == _origin(report) == _origin(pointer)
            and dpi == pointer["dpi"] == display["dpi"] and contains(display["bounds"], bounds)
            and (not marked or contains(bounds, report["annotationGeometry"]["button"])))


class RasterReplay:
    def __init__(self, read_member, *, reference=False, archived_media=None):
        self.read = read_member
        self.reference = reference
        self.archived_media = archived_media or {}
        self.rows = {}
        self.initial = {}
        observed_ids = set()
        for row in self.load("captures.json"):
            stage = row.get("stage") or Path(row["file"]).stem
            require(stage not in self.rows, f"duplicate observer stage: {stage}")
            self.rows[stage] = row
            if "requestId" in row:
                require(type(row["requestId"]) is int and row["requestId"] not in observed_ids,
                        f"{stage}: duplicated or invalid observed request ID")
                observed_ids.add(row["requestId"])
            if stage in ("initial", "wide-fixture"):
                self.initial.update(row)
        self.frames = {"sent": {}, "received": {}}
        for line in self.load("frames.json"):
            frame = json.loads(line["text"])
            if "id" not in frame:
                continue
            direction = self.frames[line["direction"]]
            request_id = frame["id"]
            require(type(request_id) is int and request_id not in direction, "duplicate or invalid wire ID")
            direction[request_id] = frame

    def load(self, name):
        return json.loads(self.read(name))

    def call(self, stage, tool):
        row = self.rows[stage]
        request_id = row["requestId"]
        request = self.frames["sent"][request_id]
        reply = self.frames["received"][request_id]
        args = request["params"]["arguments"]
        require(request["method"] == "tools/call" and request["params"]["name"] == tool
                and isinstance(args, dict) and "result" in reply and "error" not in reply,
                f"{stage}: wrong original tools/call exchange")
        for key in ("arguments", "settings"):
            if key in row:
                require(row[key] == args, f"{stage}: observer arguments differ from the wire")
        return row, request, reply

    def _raster(self, member, encoding, size, expected_digest):
        path = PurePosixPath(member)
        require(path.name == member and member not in (".", "..") and "\\" not in member, "unsafe media member")
        data = self.read(member)
        digest = _digest(data)
        require(expected_digest is None or expected_digest == digest, f"{member}: raster digest differs")
        with Image.open(io.BytesIO(data)) as image:
            require(image.format == encoding and image.size == size, f"{member}: wrong decoded raster")
            image.load()
        return data, {"member": member, "format": encoding, "size": list(size), "sha256": digest}

    def image(self, stage, tool, *, preview_only=False):
        row, request, reply = self.call(stage, tool)
        result = reply["result"]
        image, text = result["content"]
        require(not result.get("isError") and image["type"] == "image" and image["mimeType"] == "image/webp"
                and text["type"] == "text", f"{stage}: expected inline WebP and metadata")
        inline = base64.b64decode(image["data"], validate=True)
        meta = json.loads(text["text"])
        require(not meta.get("error") and result.get("structuredContent", meta) == meta,
                f"{stage}: conflicting raster metadata")
        args = request["params"]["arguments"]
        report = row.get("window", self.initial.get("window"))
        geometry = row.get("geometry", self.initial.get("geometry"))
        bounds = geometry[0] if geometry else meta.get("window_bounds")
        compositor_frame = stage in ("stock-compositor-frame", "opt-in-compositor-never-bitblt") and "rasterSize" in row
        size = (tuple(row["rasterSize"]) if compositor_frame else _dimensions(bounds) if geometry
                else tuple(row.get("windowSize", self.initial.get("windowSize"))))
        if bounds and not compositor_frame:
            require(_dimensions(bounds) == size, "raster size differs from retained observation")
        for key, expected in {"hwnd": int(report["hwnd"]), "process_id": report["pid"]}.items():
            if not self.reference or key in meta:
                require(meta[key] == expected, f"{stage}: {key} differs from observed window")
        if geometry and "dpi" in meta:
            require(meta["dpi"] == geometry[2], f"{stage}: DPI differs from observed window")
        if bounds and "window_bounds" in meta:
            require(all(meta["window_bounds"][key] == value for key, value in bounds.items()),
                    f"{stage}: window bounds differ")
        width = min(size[0], args.get("max_width", 1568))
        dimensions = width, max(1, size[1] * width // size[0])
        require((meta["width"], meta["height"], meta["preview_width"]) == (*dimensions, width)
                and (self.reference or meta["preview_sha256"] == _digest(inline)), f"{stage}: preview size or digest differs")
        media = {"preview": {"format": "WEBP", "size": list(dimensions), "sha256": _digest(inline)}}
        hd = None
        encoding = "WEBP"
        retained = row.get("media", self.archived_media.get(stage, {"hd": row.get("file")}))
        if preview_only:
            require(tool == SCREEN and not any(k.startswith(("hd_", "raw_", "crop_")) or k == "sha256" for k in meta),
                    "preview-only response claims persisted files")
            if not self.reference:
                verify_target_comparison(meta, report, size, (args["expected_physical_width"], args["expected_physical_height"]))
        else:
            encoding = ("WEBP" if args.get("format") not in ("png", "jpeg") else args["format"].upper())
            require(meta["format"] == encoding.lower() and bool(meta["hd_path"]), f"{stage}: wrong HD result")
            hd, media["hd"] = self._raster(retained["hd"], encoding, dimensions,
                                           meta.get("sha256") if self.reference else meta["sha256"])
        if tool == ANNOTATION:
            marks = meta["elements"]
            require(meta["element_count"] == len(marks) and type(meta["generation"]) is int, "wrong annotation index")
            root_only = stage == "root-only"
            controls = (("button", ACTION, "Record fixture action"), ("text", "nativeAnnotationText", "Annotation text witness"))
            indexed = {}
            if args.get("compact", True):
                labels = [re.fullmatch(r"([1-9][0-9]*): (.+)", mark) for mark in marks if isinstance(mark, str)]
                require(len(labels) == len(marks) and all(labels), "invalid compact annotation index")
                for label in labels:
                    indexed.setdefault(label[2], int(label[1]))
            elif root_only:
                require([mark["type"] for mark in marks] == ["Window"], "depth zero must identify only the root")
            else:
                for _, automation_id, _ in controls:
                    numbers = [mark.get("id") for mark in marks if mark.get("automationId") == automation_id]
                    require(len(numbers) <= 1, "duplicate fixture control in the annotation index")
                    if numbers:
                        require(type(numbers[0]) is int and numbers[0] > 0, "invalid annotation element number")
                        indexed[automation_id] = numbers[0]
            independent = report["annotationGeometry"]
            boxes = []
            for key, automation_id, name in controls:
                if key == "text" and stage == "button-index":
                    break
                number = indexed.get(name if args.get("compact", True) else automation_id)
                if key == "text" and self.reference and not root_only and number is None:
                    continue
                require(root_only or number is not None, "fixture control is missing from the annotation index")
                rect = independent[key]
                box = tuple((rect[edge] - bounds[origin]) * dimensions[axis] // size[axis]
                            for edge, origin, axis in (("left", "left", 0), ("top", "top", 1),
                                                        ("right", "left", 0), ("bottom", "top", 1)))
                boxes.append((number, box))
            if hd is not None:
                marker = INVOKED if stage == "published-index" else INITIAL
                for data, codec in ((inline, "WEBP"), (hd, encoding)):
                    verify_annotation_pixels(data, codec, dimensions, boxes, marked=not root_only,
                                             numbered=not self.reference, expected_marker=marker)
        elif stage == "stock-compositor-frame":
            require(not self.reference and meta["method"] == "WindowsGraphicsCapture"
                    and args["compositor_fallback"] is True and meta["fallback_reason"] == "probable_black_printwindow"
                    and row["foregroundBefore"] == row["foregroundAfter"] and not row["foregroundEvents"],
                    "stock black-primary WGC and preserved foreground were not observed")
            with Image.open(io.BytesIO(inline)) as decoded:
                require(decoded.format == "WEBP" and decoded.size == dimensions
                        and max(abs(a - b) for a, b in zip(decoded.convert("RGB").getpixel(tuple(row["marker"])),
                                                          row["markerRgb"], strict=True)) <= 24,
                        "WGC preview lacks the calibration marker")
        else:
            verify_pixels(inline, "WEBP", dimensions, INITIAL)
            if hd is not None:
                verify_pixels(hd, encoding, dimensions, INITIAL)
        if not preview_only and args.get("evidence") is True:
            raw_size = meta["raw_width"], meta["raw_height"]
            require(raw_size == size and meta["raw_mime"] == "image/png" and bool(meta["raw_path"]),
                    "raw evidence differs from the physical window")
            raw, media["raw"] = self._raster(retained["raw"], "PNG", raw_size, meta["raw_sha256"])
            if stage == "stock-compositor-frame":
                with Image.open(io.BytesIO(raw)) as decoded:
                    require(decoded.convert("RGB").getpixel(tuple(row["marker"])) == tuple(row["markerRgb"]),
                            "WGC raw marker differs from the fixture")
                require(row["rawSha256"] == media["raw"]["sha256"] and int(row["frameTimeTicks"]) > 0,
                        "WGC original frame was not witnessed")
            else:
                verify_pixels(raw, "PNG", raw_size, INITIAL)
            crop = tuple(args.get("crop_" + key) for key in ("x", "y", "width", "height"))
            if any(v is not None for v in crop):
                x, y, w, h = crop
                require(meta["crop_rect"] == dict(x=x, y=y, width=w, height=h) and bool(meta["crop_path"]),
                        "crop metadata differs from the physical request")
                cropped, media["crop"] = self._raster(retained["crop"], "PNG", (w, h), meta["crop_sha256"])
                with Image.open(io.BytesIO(raw)) as original, Image.open(io.BytesIO(cropped)) as cut:
                    require(original.convert("RGBA").crop((x, y, x + w, y + h)).tobytes() == cut.convert("RGBA").tobytes(),
                            "decoded crop differs from the original physical pixels")
            else:
                require("crop_path" not in meta, "an unrequested crop was published")
        if stage == "opt-in-printwindow":
            require(args["compositor_fallback"] is True and meta["method"] == "PrintWindow"
                    and meta["evidence_grade"] == "lossless_raster", "opt-in bypassed a usable PrintWindow")
        if stage == "opt-in-compositor-never-bitblt":
            require(args["compositor_fallback"] is True and meta["method"] == "WindowsGraphicsCapture"
                    and row["nativeAttempts"] == ["primary-black-injected", "compositor"]
                    and row["foregroundBefore"] == row["foregroundAfter"] and row["foregroundEvents"] == [],
                    "opt-in selected typed BitBlt or changed foreground")
        if stage == "matched-geometry" and not self.reference:
            verify_target_comparison(meta, report, size, size)
        if stage == "prior-observation-typed-bitblt":
            require(meta["method"] == "BitBlt" and meta["evidence_grade"] == "typed_bitblt_fallback"
                    and row["nativeAttempts"] == ["primary-black-injected", "alternate"]
                    and row["foregroundBefore"] == row["foregroundAfter"] == int(row["witness"]["hwnd"])
                    and [event[0] for event in row["foregroundEvents"]] == [int(report["hwnd"]), row["foregroundBefore"]],
                    "controlled typed BitBlt or restoration was not observed")
        return self._record(row, request, reply, media=media)

    def _record(self, row, request, reply, **checked):
        # The original base64 stays in frames.json, outside the per-trace JSON size limit.
        return {"request": request, "reply": {"member": "frames.json", "id": reply["id"],
                                               "sha256": _digest(json.dumps(reply, sort_keys=True).encode())},
                "witness": row.get("stage", row.get("file")), **checked}

    def core_display(self):
        initial = self.rows["initial"]
        return self.require_placed(initial, initial["window"], initial["cover"], initial["coverGeometry"])

    def require_placed(self, initial, target, cover, cover_geometry):
        display = initial.get(core_display_key(self.reference))
        if self.reference:
            require(display == PRIMARY_DISPLAY, "frozen wheel did not use the attested 96-DPI primary")
        else:
            require(isinstance(display, dict) and display.get("dpi") == 288,
                    "native raster did not use the attested 288-DPI secondary")
        require(initial["covered"] is True
                and placed_receiver(initial["originalWindow"], target, initial["geometry"], display, marked=True)
                and placed_receiver(initial["originalCover"], cover, cover_geometry, display)
                and _origin(target)[0] != _origin(cover)[0] and target["pid"] != cover["pid"],
                "core raster no longer shows both original receivers on its attested display")
        return display

    def click(self, stage, annotation_stage, *, non_unit_dpi=False):
        row, request, reply = self.call(stage, CLICK)
        annotation, annotation_request, annotation_reply = self.call(annotation_stage, ANNOTATION)
        require(annotation_request["id"] < request["id"], "click did not use an earlier annotation")
        meta = json.loads(annotation_reply["result"]["content"][-1]["text"])
        args = request["params"]["arguments"]
        marks = [mark for mark in meta["elements"] if mark.get("automationId") == ACTION]
        require(len(marks) == 1 and args["element_id"] == marks[0]["id"], "click did not use the actual receiver mark")
        require(args.get("generation") == (meta["generation"] if stage == "click-explicit-generation" else None),
                "click generation does not describe the case")
        before, after = row["before"], row["after"]
        require(_origin(before) == _origin(after) == _origin(annotation["window"]), "annotated receiver lifetime changed")
        foreign_before, foreign_after = row["foreignBefore"], row["foreignAfter"]
        require(_origin(foreign_before) == _origin(foreign_after) != _origin(before), "decoy witness was substituted")
        placement = {}
        display_key = core_display_key(self.reference)
        if display_key in self.initial:
            display = self.require_placed(self.initial, before, foreign_before, row["coverGeometry"])
            self.require_placed(self.initial, after, foreign_after, row["coverGeometry"])
            placement = {display_key: display, "targetBounds": annotation["geometry"][0],
                         "coverBounds": row["coverGeometry"][0], "clientOrigin": row["clientOrigin"]}
        require_no_delivery(foreign_before["pointer"], foreign_after["pointer"])
        require(foreign_before["invokeCount"] == foreign_after["invokeCount"] and
                after["invokeCount"] == before["invokeCount"] + 1 and
                before["annotationOverlayClicks"] == after["annotationOverlayClicks"] == 0,
                "original receiver did not change exactly once with decoys unchanged")
        rect = before["annotationGeometry"]["button"]
        require(rect == annotation["window"]["annotationGeometry"]["button"], "published mark moved before click")
        point = {"x": (rect["left"] + rect["right"]) // 2, "y": (rect["top"] + rect["bottom"]) // 2}
        body = envelope(reply["result"])["data"]
        require(body == {"clicked": True, "element": marks[0]["name"], "position": point}, "click reply differs from the original mark")
        before_pointer, after_pointer = before["pointer"], after["pointer"]
        require(_origin(before_pointer) == _origin(after_pointer) == _origin(before), "packet witness names a different window")
        dpi = before_pointer["dpi"]
        require(not non_unit_dpi or (dpi != 96 and dpi == annotation["geometry"][2]
                                     and meta["width"] < _dimensions(annotation["geometry"][0])[0]),
                "non-unit DPI and reduced preview were not measured")
        origin = row.get("clientOrigin") or [meta["window_bounds"]["left"], meta["window_bounds"]["top"]]
        client = point["x"] - origin[0], point["y"] - origin[1]
        if self.reference:
            packets = button_packets(before_pointer, after_pointer)
            require([p["kind"] for p in packets] == ["left-down", "left-up"]
                    and all(p["mapped"] and (p["screenX"], p["screenY"]) == (point["x"], point["y"])
                            and (p["clientX"], p["clientY"]) == client and p["dpi"] == dpi for p in packets),
                    "wheel did not deliver a physical button pair at the original mark")
        else:
            packets = require_delivery(before_pointer, after_pointer, point, client=client, dpi=dpi)
            require(packets == row["signedPair"], "retained signed-pair summary differs from pointer witness")
        return self._record(row, request, reply, annotationRequestId=annotation_request["id"], dpi=dpi, packets=packets, **placement)

    def refusal(self, stage, tool, *, inventory=False):
        row, request, reply = self.call(stage, tool)
        error = envelope(reply["result"], refused=True)["error"]
        require("unknown" not in error.lower() or stage == "unknown-affinity", "outcome uncertainty is not a refusal")
        if inventory:
            require("filesBefore" in row and "filesAfter" in row and row["filesBefore"] == row["filesAfter"],
                    f"{stage}: refusal lacks unchanged file inventory")
        if tool == CLICK:
            for a, b in (("before", "after"), ("foreignBefore", "foreignAfter")):
                require(_origin(row[a]) == _origin(row[b]) and row[a]["invokeCount"] == row[b]["invokeCount"],
                        f"{stage}: refusal changed a receiver")
                require_no_delivery(row[a]["pointer"], row[b]["pointer"])
            require(row["foregroundBefore"] == row["foregroundAfter"], "refusal changed foreground")
        return self._record(row, request, reply, error=error)

    def cleanup(self, *, expect_retained=True):
        row, request, reply = self.call("stop", "stop_debug")
        require(envelope(reply["result"])["state"] == "idle" and self.load("summary.json")["natural_eof"] is True
                and isinstance(row["filesBefore"], (list, dict)) and bool(row["filesBefore"]) == expect_retained
                and row["filesAfter"] == [] and row["survivors"] == [],
                "natural EOF and observed file/process cleanup are required")
        return self._record(row, request, reply)


def _check_stage(replay, stage):
    if stage == "opt-in-compositor-never-bitblt":
        row, request, reply = replay.call(stage, SCREEN)
        require(request["params"]["arguments"]["compositor_fallback"] is True
                and row["nativeAttempts"] == ["primary-black-injected", "compositor"]
                and row["foregroundBefore"] == row["foregroundAfter"] and row["foregroundEvents"] == [],
                "opt-in selected typed BitBlt or changed foreground")
        if all(block["type"] == "text" for block in reply["result"]["content"]):
            error = envelope(reply["result"], refused=True)
            require(error["code"] == "PHYSICAL_CAPTURE_PROVENANCE_UNAVAILABLE", "unexpected compositor refusal")
            return replay.refusal(stage, SCREEN, inventory=True)
    if stage in PROFILE_CALLS[CLICK]:
        annotation = replay.rows[stage]["annotationStage"]
        replay.image(annotation, ANNOTATION)
        require(replay.rows[stage]["clientOrigin"], "independent physical client origin is required")
        return replay.click(stage, annotation, non_unit_dpi=not replay.reference and stage == "click-explicit-generation")
    if stage in PROFILE_CALLS[ANNOTATION]:
        row = replay.rows[stage]
        require(row.get("covered", replay.initial.get("covered")) is True, "annotated fixture was not independently covered")
        return replay.image(stage, ANNOTATION)
    if stage in (*PROFILE_CALLS[SCREEN], "stock-compositor-frame", "prior-observation-typed-bitblt",
                 "opt-in-compositor-never-bitblt", "opt-in-printwindow", "size-only-mismatch-outside-crop"):
        preview_only = stage == "size-only-mismatch-outside-crop"
        record = replay.image(stage, SCREEN, preview_only=preview_only)
        row = replay.rows[stage]
        args = record["request"]["params"]["arguments"]
        if stage in PROFILE_CALLS[SCREEN]:
            require(row.get("covered", replay.initial.get("covered")) is True, "ordinary fixture was not independently covered")
        if stage == "omitted-width":
            expect_width = _dimensions(row["geometry"][0])[0] if replay.reference else 1568
            require(args == {} and record["media"]["preview"]["size"][0] == expect_width,
                    "omitted width did not preserve the reference size or cap the oversized native raster")
        if stage in ("narrow", "jpeg", "png"):
            codec = {"narrow": "webp", "jpeg": "jpeg", "png": "png"}[stage]
            require(args.get("format") == codec and "max_width" in args and not args.get("evidence"),
                    "ordinary format and explicit width were not exercised")
        if stage == "raw-with-null-crop":
            require("raw" in record["media"] and "crop" not in record["media"], "uncropped raw evidence was not observed")
        if stage == "raw-and-crop":
            width, height = _dimensions(row["geometry"][0])
            require("crop" in record["media"] and (args["crop_x"], args["crop_y"], args["crop_width"], args["crop_height"])
                    == (width // 2 - 14, height // 2 - 9, 29, 19), "centered lossless physical crop not observed")
        if stage == "matched-geometry":
            require("raw" in record["media"], "strict match did not retain evidence")
            _strict_request(row, args, wrong=False)
        if preview_only:
            _strict_request(row, args, wrong=False, match=False)
            width, height = _dimensions(row["geometry"][0])
            require((args["expected_physical_width"], args["expected_physical_height"], args["crop_x"],
                     args["crop_y"], args["crop_width"], args["crop_height"]) == (width + 19, height + 11, width, 0, 1, 1),
                    "size-only mismatch did not leave an out-of-raster crop unapplied")
            require(row["filesBefore"] == row["filesAfter"], "size mismatch changed retained files")
        return record
    tool = (ANNOTATION if stage == "stale-root" else CLICK if stage in
            ("no-marks", "missing-number", "explicit-stale-generation", "same-bounds-different-receiver", "moved-mark")
            else SCREEN)
    record = replay.refusal(stage, tool, inventory=True)
    row = replay.rows[stage]
    if stage == "wrong-hwnd":
        args = record["request"]["params"]["arguments"]
        target, cover = _origin(row["window"]), _origin(replay.initial["cover"])
        require(type(args.get("expected_hwnd")) is int and args["expected_hwnd"] == cover[0] > 0
                and cover[0] != target[0] and cover[1] != target[1], "wrong HWND case lacks the observed independent cover")
        _strict_request(row, args, wrong=True)
    if stage == "stale-root":
        original, replacement = _origin(row["window"]), _origin(row["replacement"])
        require(original[0] != replacement[0] and original[1:] == replacement[1:],
                "same-lifetime HWND replacement was not observed")
    if stage == "protected-affinity":
        require(row["affinity"] == 0x11 and row["foregroundBefore"] == row["foregroundAfter"]
                and row["foregroundEvents"] == [], "protected window refusal lacks affinity or focus witness")
    if stage == "unknown-affinity":
        require(row["affinityReadSucceeded"] is False and row["nativeAttempts"] == []
                and replay.read("controlled-affinity.log").splitlines() == [b"policy-unknown"]
                and row["foregroundBefore"] == row["foregroundAfter"] and row["foregroundEvents"] == [],
                "controlled unknown affinity was not observed before any capture attempt")
        for a, b in (("before", "after"), ("foreignBefore", "foreignAfter")):
            require(_origin(row[a]) == _origin(row[b]) and row[a]["invokeCount"] == row[b]["invokeCount"],
                    "unknown affinity changed the observed receiver")
            require_no_delivery(row[a]["pointer"], row[b]["pointer"])
    if stage == "failed-cohort-publication":
        require(row["publicationFailureObserved"] is True, "publication failure was not independently observed")
    if stage == "same-bounds-different-receiver":
        before = row["before"]
        expected_hit = list(_origin(before)[:2])
        require(before["annotationOverlay"] == before["annotationGeometry"]["button"]
                and before["annotationOverlayReceivesCenter"] is True
                and row.get("hitBefore") == row.get("hitAfter") == expected_hit
                and before["annotationOverlayClicks"] == row["after"]["annotationOverlayClicks"] == 0
                and "receiver changed" in record["error"].lower(), "same-bounds decoy was not the isolated refusal")
    if stage in ("moved-mark", "explicit-stale-generation", "no-marks", "missing-number") and not replay.reference:
        observed = replay.rows[row["annotationStage"]]
        _, mark_request, mark_reply = replay.call(row["annotationStage"], ANNOTATION)
        require(mark_request["id"] < record["request"]["id"], "refusal annotation occurred after the action")
        marks = json.loads(mark_reply["result"]["content"][-1]["text"])
        args = record["request"]["params"]["arguments"]
        if stage == "moved-mark":
            require(observed["window"]["annotationGeometry"]["button"] != row["before"]["annotationGeometry"]["button"],
                    "annotated receiver geometry did not change")
        elif stage == "explicit-stale-generation":
            require(type(args["generation"]) is int and args["generation"] < marks["generation"],
                    "request generation was not stale")
        elif stage == "no-marks":
            require(marks["elements"] == [], "annotation index was not empty")
        else:
            require(all(mark["id"] != args["element_id"] for mark in marks["elements"]), "requested mark was present")
    return record


def _strict_request(row, args, *, wrong, match=True):
    require(args["evidence"] is True and (args["expected_hwnd"] != int(row["window"]["hwnd"])) == wrong
            and ((args["expected_physical_width"], args["expected_physical_height"]) == _dimensions(row["geometry"][0])) == match,
            "strict request does not match the intended physical HWND/size case")


def _receipt_inputs(output, package, source, run, attempt, job):
    require(re.fullmatch(r"[0-9a-f]{40}", source) is not None and all(type(n) is int and n > 0 for n in (run, attempt, job)),
            "invalid exact hosted source/run/attempt/job identity")
    package_hash = sha256(package)
    with ZipFile(package) as bundle:
        def digest_member(name):
            require(bundle.namelist().count(name) == 1, f"missing or ambiguous package member: {name}")
            with bundle.open(name) as data:
                return stream_sha256(data)
        host_hash = digest_member(HOSTS[PLATFORM])
        bridge_hash = digest_member("bridge/FlaUIBridge.exe")
    header = {"card": CARD, "platform": PLATFORM, "sourceSha": source, "packageSha256": package_hash}
    stamp = {**header, "runId": run, "attempt": attempt, "jobId": job, "hostSha256": host_hash}
    require(json.loads((output / "identity.json").read_bytes()) == {**stamp, "wheelSha256": DIGEST,
                                                                     "bridgeSha256": bridge_hash},
            "capture identity does not bind to the exact package, wheel, and hosted run")
    return header, stamp, bridge_hash


def _display_layout(rows):
    require(isinstance(rows, list) and bool(rows), "missing or malformed display layout")
    layout = {}
    for row in rows:
        fields = ("Left", "Top", "Right", "Bottom", "Dpi")
        require(isinstance(row, dict) and isinstance(row.get("Name"), str) and bool(row["Name"])
                and type(row.get("Hwnd")) is int and row["Hwnd"] > 0
                and type(row.get("Primary")) is bool and all(type(row.get(key)) is int for key in fields)
                and row["Left"] < row["Right"] and row["Top"] < row["Bottom"] and row["Dpi"] > 0
                and "ObserverError" in row and row["ObserverError"] is None
                and "ObserverCloseError" in row and row["ObserverCloseError"] is None,
                "malformed display layout observation")
        interfaces = row.get("Interfaces")
        require(isinstance(interfaces, list) and bool(interfaces)
                and all(isinstance(interface, str) and bool(interface) for interface in interfaces)
                and row["Name"] not in layout, "unidentified or duplicate display in layout")
        layout[row["Name"]] = (row["Primary"], *(row[key] for key in fields), tuple(sorted(interfaces)))
    return layout


def prepared_display(displays):
    require(isinstance(displays, (list, tuple)), "missing independently observed raster displays")
    rows = list(displays)
    _display_layout(rows)
    return _secondary(rows)


def _display_cleanup(info):
    cleanup = info.get("cleanup")
    require(isinstance(cleanup, dict) and cleanup.get("status") == "completed" and cleanup.get("errors") == []
            and all(cleanup.get(key) is True for key in ("deviceAbsent", "packageAbsent", "layoutRestored")),
            "guest display device, package or layout was not restored")
    pnp = info.get("pnp")
    require(isinstance(pnp, dict) and pnp.get("registerState") == "registered" and pnp.get("started") is True,
            "missing owned display device")
    instance = pnp.get("instanceId")
    package = pnp.get("publishedInf")
    staged = pnp.get("stage")
    require(isinstance(instance, str) and re.fullmatch(r"ROOT\\MttVDD\\[^\\]+", instance, re.IGNORECASE)
            and isinstance(package, str) and re.fullmatch(r"oem[0-9]+\.inf", package, re.IGNORECASE)
            and isinstance(staged, dict) and staged.get("nativeStatus") == "copied" and staged.get("publishedInf") == package,
            "missing exact owned display device or staged package identity")
    publisher = info.get("publisher")
    require(isinstance(publisher, dict) and publisher.get("policy") == "guest-only-leaf"
            and publisher.get("store") == r"LocalMachine\TrustedPublisher"
            and isinstance(publisher.get("signerSha256"), str)
            and re.fullmatch(r"[a-fA-F0-9]{64}", publisher["signerSha256"])
            and publisher.get("presentAtStaging") is True and publisher.get("baselineRestored") is True
            and type(publisher.get("presentBefore")) is bool and publisher.get("presentAfter") is publisher["presentBefore"]
            and (publisher.get("addState"), publisher.get("removeState")) == (
                ("preexisting", "not-attempted") if publisher["presentBefore"] else ("owned", "removed")),
            "guest publisher baseline was not restored")
    return instance, package, publisher


def _completed_driver_command(state, detail):
    return (state == "exited" and isinstance(detail, dict) and detail.get("state") == "exited"
            and type(detail.get("exitCode")) is int and detail["exitCode"] == 0 and detail.get("processExited") is True)


def _package_absent(stages, package):
    require(len(stages) in (1, 4), "missing complete driver cleanup inventory")
    name, state, inventory = stages[0]
    require(name == "driver.inventory.before-cleanup" and _completed_driver_command(state, inventory)
            and inventory.get("stdoutTruncated") is False and isinstance(inventory.get("stdout"), str),
            "missing complete driver inventory before cleanup")
    if len(stages) == 4:
        _, _, command = stages[1]
        _, deleted, result = stages[2]
        name, state, final = stages[3]
        require([entry[:2] for entry in stages[1:3]] == [("driver.delete", "start"), ("driver.delete", "exited")]
                and re.search(rf"(?im):[ \t]*{re.escape(package)}[ \t]*\r?$", inventory["stdout"]) is not None
                and isinstance(command, dict) and command.get("arguments") == ["/delete-driver", package]
                and _completed_driver_command(deleted, result) and name == "driver.inventory.after-cleanup"
                and _completed_driver_command(state, final) and final.get("stdoutTruncated") is False,
                "missing exact driver deletion and final inventory")
        inventory = final
    require(inventory.get("stdout") == "", "display driver package still in final inventory")


def _display_evidence(output, stamp):
    path = output / "ncd-031-display-topology.json"
    require(path.is_file(), "missing final display receipt")
    active_path = output / "active-topology.json"
    require(active_path.is_file(), "missing active display attestation")
    return _display_samples(path.read_bytes(), active_path.read_bytes(), stamp)


def _display_samples(raw, active_raw, stamp, *, completed=True):
    info = json.loads(raw)
    require(isinstance(info, dict) and info.get("status") == ("INSTALLED_RASTER_OBSERVED" if completed else "TOPOLOGY_ADMITTED")
            and info.get("mode") == "guest-publisher", "missing installed raster display observation")
    runner = info.get("runner")
    require(isinstance(runner, dict) and runner.get("sha") == stamp["sourceSha"]
            and all(runner.get(key) == str(stamp[key]) for key in ("runId", "attempt", "jobId"))
            and runner.get("job") == "raster-qualification" and runner.get("environment") == "github-hosted"
            and runner.get("architecture") == "X64", "foreign exact hosted raster display observation")
    edid = info.get("edid")
    require(isinstance(edid, dict) and edid.get("hardwareId") == "NCDD031" and edid.get("admission") == "ADMITTED",
            "guest display was not admitted")
    pair = json.loads(active_raw)
    display = _secondary(pair)
    primary, secondary = pair
    active = _display_layout(pair)
    interfaces = active[secondary["Name"]][-1]
    require(len(interfaces) == 1 and interfaces[0].upper().startswith(r"\\?\DISPLAY#NCDD031#")
            and interfaces[0] not in active[primary["Name"]][-1],
            "active attestation has no admitted secondary device")
    require(_display_layout(info.get("during")) == active, "active attestation differs from the provisioner layout")
    if completed:
        require(_display_layout(info.get("afterRaster")) == active, "live display layout changed during raster capture")
    baseline = {primary["Name"]: active[primary["Name"]]}
    require(_display_layout(info.get("before")) == baseline and _display_layout(info.get("after")) == baseline,
            "original display baseline was not restored")

    instance, package, publisher = _display_cleanup(info)
    stages = info.get("stages")
    require(isinstance(stages, list) and all(isinstance(stage, dict) for stage in stages), "malformed display stages")
    capture = "raster.installed-capture"
    inventories = ("driver.inventory.before-cleanup", "driver.inventory.after-cleanup")
    selected = [(stage.get("name"), stage.get("state"), stage.get("detail")) for stage in stages
                if stage.get("name") in (capture, "device.verify-absent", "publisher.restore", "driver.delete", *inventories)
                and not (stage.get("state") == "start" and stage.get("name") in ("publisher.restore", *inventories))]
    terminal = selected[1] if len(selected) > 1 else ()
    require((terminal == (capture, "completed", None) if completed else terminal[:2] == (capture, "failed"))
            and selected[:1] == [(capture, "start", None)]
            and selected[2:3] == [("device.verify-absent", "absent", instance)]
            and selected[-1:] == [("publisher.restore", "completed", publisher)],
            "raster capture and subsequent exact display cleanup were not observed in order")
    _package_absent(selected[3:-1], package)
    return display, {"path": "ncd-031-display-topology.json", "sha256": _digest(raw)}


def _prepared_process(replay, summary, stamp, side, journey, stages):
    require(all(summary.get(key) == value for key, value in stamp.items()),
            f"{side}/{journey}: unrelated or historical prepared capture")
    inputs = stamp["inputs"]
    controlled = journey in ("affinity", "typed-bitblt")
    calibration = journey in ("protected", "stock-compositor")
    peer = "reference" if side == "reference" else "host"
    bridge = "frozenBridge" if side == "reference" else "controlled" if controlled else "bridge"
    fixture = inputs["calibration" if calibration else "fixture"]
    require(summary["host_sha256"] == inputs[peer]["sha256"]
            and summary["bridge_sha256"] == inputs[bridge]["sha256"]
            and summary["controlledTransport"] is controlled, f"{side}/{journey}: wrong prepared executable")
    if journey not in ("core", "affinity"):
        require(summary["debugger_sha256"] == inputs["adapter"]["sha256"]
                and summary["fixture_sha256"] == inputs["fixture"]["sha256"]
                and (not calibration or summary["calibration_fixture_sha256"] == fixture["sha256"]),
                f"{journey}: wrong debugger or fixture bytes")
    if controlled:
        trace = replay.load(f"controlled-{'affinity' if journey == 'affinity' else 'primary'}.log.identity.json")
        require(trace["source_identity"] == stamp["controlledSourceSha256"], f"{journey}: wrong controlled source")
        for assembly, name in (("bridge_assembly", "controlledBridgeAssembly"), ("host_assembly", "controlledHostAssembly")):
            require(trace[assembly]["sha256"] == inputs[name]["sha256"], f"{journey}: wrong controlled assembly")

    process = summary["processExit"]
    require(type(process["pid"]) is int and process["pid"] > 0 and type(process["exitCode"]) is int
            and process["exitCode"] == process["tailBytes"] == 0 and process["survivors"] == [],
            f"{side}/{journey}: no clean original peer exit")
    (start,) = (call for call in replay.frames["sent"].values() if call.get("method") == "tools/call"
                and call["params"]["name"] == "start_debug")
    args = start["params"]["arguments"]
    started = envelope(replay.frames["received"][start["id"]]["result"])
    require(args["program"] == fixture["path"] and args["pre_build"] is False and args["stop_at_entry"] is False
            and started["data"]["success"] is True and all(
                start["id"] < replay.rows[stage]["requestId"] < replay.rows["stop"]["requestId"] for stage in stages),
            f"{side}/{journey}: capture outside the exact launched session")
    if journey == "protected":
        require(args["env"]["NETCOREDBG_TEST_CAPTURE_CALIBRATION"] == "compositor-protected",
                "wrong protected calibration fixture mode")
        _prepared_protection(replay, process["pid"], inputs)


def _prepared_protection(replay, host_pid, inputs):
    row, request, reply = replay.call("protected-affinity", SCREEN)
    args = request["params"]["arguments"]
    target, cover = row["window"], row["cover"]
    before = row["before"]
    session = before["session"]
    require(type(session) is int and session > 0 and before == row["after"] and before["hostPid"] == host_pid
            and row["covered"] is True and before["affinity"] == row["affinity"] == 0x11
            and target["pid"] != cover["pid"] and target["hwnd"] != cover["hwnd"],
            "protected capture did not retain an independent same-session receiver and cover")
    for key, owner in (("target", target), ("cover", cover)):
        sample = before[key]
        require(sample["session"] == session and type(sample["pid"]) is int and sample["pid"] == owner["pid"] > 0
                and type(sample["hwnd"]) is int and sample["hwnd"] == owner["hwnd"] > 0
                and type(sample["birth"]) in (int, float) and sample["birth"] > 0,
                f"protected capture lost the original {key}")
    require(PureWindowsPath(before["target"]["image"]) in (
                PureWindowsPath(inputs["calibrationHost"]["path"]), PureWindowsPath(inputs["runtime"]["path"]))
            and PureWindowsPath(before["cover"]["image"]) == PureWindowsPath(inputs["fixtureHost"]["path"]),
            "protected window and cover do not belong to the prepared fixtures")
    require(args["compositor_fallback"] is True and args["expected_hwnd"] == target["hwnd"],
            "protected request did not name the original HWND")
    _strict_request(row, args, wrong=False)
    error = envelope(reply["result"], refused=True)
    require(error == row["refusal"] and set(error) <= {"error", "state", "code", "next_actions", "message"}
            and error.get("code") == "PHYSICAL_CAPTURE_PROVENANCE_UNAVAILABLE" and "policy forbids" in error["error"]
            and row["filesBefore"] == row["filesAfter"] == [] and "media" not in row
            and replay.rows["stop"]["pid"] == target["pid"],
            "protected capture did not refuse without pixels or retained files on the original receiver")


def _observed_catalogue(replay):
    tools = {}
    for ident, frame in replay.frames["sent"].items():
        if frame.get("method") == "tools/list":
            for schema in replay.frames["received"][ident]["result"]["tools"]:
                name = schema["name"]
                if name in PROFILE_CALLS:
                    require(name not in tools, f"duplicate raster tool catalogue entry: {name}")
                    tools[name] = (ident, schema["inputSchema"]["properties"])
    require(tools.keys() == PROFILE_CALLS.keys(), "missing original raster tool catalogue")
    return tools


def _replay_locations(read_member, header, stamp, bridge_hash, display, plans, *, prior=None, catalogues=None):
    peers = {side: {} if prior is None else dict(prior[side]) for side in ("candidate", "reference")}
    continuation_mode = prior is not None
    for side, observed in peers.items():
        journeys = plans[side]
        if continuation_mode:
            expected = REMAINING if side == "candidate" else {}
            require(journeys == {key: list(value) for key, value in expected.items()}, "wrong remaining-only raster journeys")
        else:
            require(isinstance(journeys, dict) and bool(journeys), f"missing {side} journey locators")
        for journey, stages in journeys.items():
            require(re.fullmatch(r"[a-z][a-z0-9-]*", journey) is not None and isinstance(stages, list) and bool(stages),
                    "invalid journey locator")
            prefix = f"{side}/{journey}"
            replay = RasterReplay(lambda name: read_member(f"{prefix}/{name}"), reference=side == "reference")
            summary = replay.load("summary.json")
            require(all(summary.get(key) == stamp[key] for key in ("runId", "attempt", "jobId"))
                    and summary["sha"] == header["sourceSha"], f"{prefix}: unrelated or historical capture")
            if side == "candidate":
                require(summary["packageSha256"] == header["packageSha256"] and summary["host_sha256"] == stamp["hostSha256"],
                        f"{prefix}: host is not from the exact package")
                if {"prior-observation-typed-bitblt", "opt-in-compositor-never-bitblt", "unknown-affinity"}.intersection(stages):
                    require(summary["bridge_sha256"] != bridge_hash and summary["controlledTransport"] is True
                            and "stock-compositor-frame" not in stages,
                            "controlled capture was not kept separate from stock capture")
                else:
                    require(summary["bridge_sha256"] == bridge_hash, f"{prefix}: stock bridge is not from the exact package")
            else:
                require(summary["wheelSha256"] == DIGEST, f"{prefix}: reference is not the pinned wheel")
            if "click-explicit-generation" in stages:
                expected_display = PRIMARY_DISPLAY if side == "reference" else display
                require(replay.core_display() == expected_display, f"{prefix}: placement differs from the active attestation")
            cleanup = replay.cleanup(expect_retained=any(stage not in ("unknown-affinity", "protected-affinity") for stage in stages))
            if catalogues is not None:
                _prepared_process(replay, summary, stamp, side, journey, stages)
                if journey == "core":
                    catalogues[side] = _observed_catalogue(replay)
            directory = f"raw/{prefix}" if catalogues is not None else prefix
            for stage in stages:
                require(stage not in observed, f"duplicate {side} case: {stage}")
                observed[stage] = {"directory": directory, **_check_stage(replay, stage), "cleanup": cleanup}
    return peers


def _original_core(path, stamp, bridge_hash):
    with ZipFile(continuation.original_artifact(path, "core")) as archive:
        old = continuation.original_stamp(archive)
        require(old["packageSha256"] == stamp["packageSha256"] and old["hostSha256"] == stamp["hostSha256"]
                and old["bridgeSha256"] == bridge_hash and old["wheelSha256"] == DIGEST,
                "remaining routes are not using the exact original installed artifacts")
        require(old["runId"] != stamp["runId"] and old["jobId"] != stamp["jobId"],
                "continuation must not relabel the original failing job")
        def read(name):
            return archive.read(f"evidence/{name}")
        display, topology = _display_samples(read("ncd-031-display-topology.json"), read("active-topology.json"), old,
                                             completed=False)
        peers = _replay_locations(read, old, old, bridge_hash, display,
                                  {"candidate": {"core": list(CANDIDATE_CORE)}, "reference": {"core": list(REFERENCE_CORE)}})
    for rows in peers.values():
        for row in rows.values():
            row["archive"] = continuation.ORIGINAL
            row["directory"] = "evidence/" + row["directory"]
    return peers, {**topology, "path": "evidence/" + topology["path"], "archive": continuation.ORIGINAL}


def _replay_journeys(output, header, stamp, bridge_hash, display, *, prior=None, catalogues=None):
    label_map = json.loads((output / "journeys.json").read_bytes())
    if catalogues is not None:
        expected = {"candidate": {"core": list(CANDIDATE_CORE), **{k: list(v) for k, v in REMAINING.items()}},
                    "reference": {"core": list(REFERENCE_CORE)}}
        require(prior is None and label_map == expected, "prepared raster needs every current journey and no historical rows")
    peers = _replay_locations(lambda name: (output / name).read_bytes(), header, stamp, bridge_hash, display,
                              label_map, prior=prior, catalogues=catalogues)
    for side, observed in peers.items():
        required = set((*CASES["AC-036-1"], *(CASES["AC-036-2"] if side == "candidate" else PAIRED_NEGATIVES)))
        require(set(observed) == required, f"{side}: incomplete or extra observation stages")
    for stage in (*CASES["AC-036-1"], *PAIRED_NEGATIVES):
        actual = peers["candidate"][stage]["request"]["params"]["arguments"]
        reference = peers["reference"][stage]["request"]["params"]["arguments"]
        local_fields = {"expected_hwnd", "element_id", "generation"}
        if stage in ("wrong-hwnd", "matched-geometry", "size-only-mismatch-outside-crop"):
            local_fields.update(("expected_physical_width", "expected_physical_height"))
        if stage in ("raw-and-crop", "size-only-mismatch-outside-crop"):
            local_fields.update(("crop_x", "crop_y"))
        require(actual.keys() == reference.keys() and all(actual[k] == reference[k] for k in actual.keys() - local_fields),
                f"{stage}: compared different public options")
    return peers


def replay_prepared_raster(output, stamp, displays):
    """Replay raw originals of this prepared NCD-006 pair, not NCD-036 archives."""
    from .native_ui_qualification_pair import CARD as PREPARED_CARD

    raw = output / "raw"
    require(stamp["card"] == PREPARED_CARD and stamp["platform"] == PLATFORM and stamp["wheelSha256"] == DIGEST
            and json.loads((raw / "identity.json").read_bytes()) == stamp, "wrong prepared raster identity")
    display = prepared_display(displays)
    require(json.loads((raw / "displays.json").read_bytes()) == list(displays), "prepared raster displays changed")
    advertised = {}
    peers = _replay_journeys(raw, stamp, stamp, stamp["bridgeSha256"], display, catalogues=advertised)
    return _prepared_groups(peers, advertised)


def _prepared_groups(peers, advertised):
    catalog = json.loads((REFERENCE / "catalog.json").read_bytes())["catalog"]["tools"]
    groups = {}
    for tool, paired_stages in PROFILE_CALLS.items():
        properties = catalog[tool]["inputSchema"]["properties"]
        received_id, wheel_properties = advertised["reference"][tool]
        require(set(wheel_properties) == set(properties) <= set(advertised["candidate"][tool][1]),
                f"prepared pair did not advertise the frozen options for {tool}")
        group = groups[tool] = []
        for field in (None, *properties):
            ident = f"tool:{tool}" if field is None else f"tool:{tool}/{field}"
            if field is None:
                actual, reference = ({stage: row for stage, row in peers[side].items()
                                      if row["request"]["params"]["name"] == tool} for side in ("candidate", "reference"))
                if tool == SCREEN:
                    # Do not substitute an ordinary capture of a protected window for an unsupported guarded call.
                    reference["protected-affinity"] = {
                        "directory": "raw/reference/core", "member": "frames.json", "catalogReplyId": received_id,
                        "limitation": "The frozen wheel does not advertise the guarded compositor_fallback option.",
                    }
            else:
                stages = [stage for stage in paired_stages if all(
                    field in rows[stage]["request"]["params"]["arguments"] for rows in peers.values())]
                require(bool(stages), f"no paired original argument for {ident}")
                actual, reference = ({stage: peers[side][stage] for stage in stages} for side in ("candidate", "reference"))
            group.append({"id": ident, "request": {stage: row["request"] for stage, row in actual.items()},
                          "reference": reference, "actual": actual,
                          "observed": "Original installed MCP exchanges, independent raster or input witnesses, and clean exits",
                          "status": "PRODUCT_WORKS"})
    return groups


def assemble(output, package, *, source, run, attempt, job, store):
    header, stamp, bridge_hash = _receipt_inputs(output, package, source, run, attempt, job)
    original = output / continuation.ORIGINAL
    if original.is_file():
        prior, display_receipt = _original_core(original, stamp, bridge_hash)
        peers = _replay_journeys(output, header, stamp, bridge_hash, None, prior=prior)
    else:
        display, display_receipt = _display_evidence(output, stamp)
        peers = _replay_journeys(output, header, stamp, bridge_hash, display)
    pending, receipt = _documents(header, stamp, peers, package.name)
    receipt["displayTopology"] = display_receipt
    receipt["packageMembers"] = {"bridge/FlaUIBridge.exe": bridge_hash}
    if store:
        (output / "traces").mkdir()
    for path, value in pending.items():
        if store:
            save(output / path, value)
        else:
            require(json.loads((output / path).read_bytes()) == value, f"retained receipt differs from replay: {path}")
    return receipt


def _documents(header, stamp, peers, package_name):
    catalog = json.loads((REFERENCE / "catalog.json").read_bytes())["catalog"]["tools"]
    pending = {}
    identity_keys = ("sourceSha", "runId", "attempt", "jobId")
    sources = None
    if any("archive" in row for observations in peers.values() for row in observations.values()):
        sources = {"core": continuation.original_source(), "continuation": {key: stamp[key] for key in identity_keys}}

    def emit(id, stages, reference_stages):
        actual = {stage: peers["candidate"][stage] for stage in stages}
        reference = {stage: peers["reference"][stage] for stage in reference_stages}
        trace_header = header
        if sources is not None:
            used = set()
            for records in (actual, reference):
                for stage, row in records.items():
                    owner = "core" if row.get("archive") == continuation.ORIGINAL else "continuation"
                    require(owner == ("core" if stage in CANDIDATE_CORE else "continuation"),
                            "raster observation is attributed to the wrong source")
                    records[stage] = dict(row, evidenceSource=owner)
                    used.add(owner)
            trace_header = {key: value for key, value in header.items() if key != "sourceSha"}
            trace_header["sources"] = sorted(used)
            if len(used) == 1:
                origin = sources[next(iter(used))]
                trace_header.update((key, origin[key]) for key in identity_keys)
        if id == "AC-036-2":
            reference["intentionalSafetyDifference"] = {
                "source": "0532ba3b77daf7b1604d86d54c91b7a05a0d7e50:src/netcoredbg_mcp/tools/ui.py:2505-2542",
                "reason": "The wheel warns on a stale generation and can send input. This replay does not ask it to do so.",
            }
        source_name = f"traces/{id.replace(':', '-').replace('/', '-')}.json"
        observed = ", ".join(stages)
        pending[source_name] = {**trace_header, "records": [{"id": id, "observed": observed, "actual": actual,
                                                     "request": {s: row["request"] for s, row in actual.items()},
                                                     "reference": reference}]}
        return {"id": id, "observed": observed, "source": source_name, "status": "PRODUCT_WORKS"}

    profiles = []
    for tool, stages in PROFILE_CALLS.items():
        profiles.append(emit(f"tool:{tool}", stages, stages))
        for field in catalog[tool]["inputSchema"]["properties"]:
            selected = tuple(stage for stage in stages if all(
                field in peer[stage]["request"]["params"]["arguments"] for peer in peers.values()))
            require(bool(selected), f"missing observed frozen option {tool}/{field}")
            profiles.append(emit(f"tool:{tool}/{field}", selected, selected))
    cases = [emit(id, stages, stages if id == "AC-036-1" else PAIRED_NEGATIVES) for id, stages in CASES.items()]
    pending["profiles.json"] = {**header, "rows": profiles}
    artifact = f"{CARD}-{PLATFORM}-{stamp['runId']}-{stamp['attempt']}"
    receipt = {**stamp, "coverage": {"tools": list(PROFILE_CALLS), "prompts": [], "resources": []},
               "ownedCleanup": True, "artifact": artifact, "packageArtifact": f"package-{artifact}",
               "packageFile": package_name, "cases": cases}
    if sources is not None:
        receipt["sources"] = sources
    pending["qualification.json"] = receipt
    return pending, receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("capture", "receipt"))
    parser.add_argument("output", type=Path)
    parser.add_argument("package", type=Path)
    parser.add_argument("job", type=int)
    args = parser.parse_args()
    require(os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted" and os.environ.get("RUNNER_OS") == "Windows"
            and os.environ.get("RUNNER_ARCH") == "X64" and args.package.name == "netcoredbg-mcp-native-windows-x64.zip",
            "official raster receipts require the isolated hosted Windows x64 package")
    store = args.mode == "capture"
    if (args.output / continuation.ORIGINAL).is_file():
        continuation.verify_harness(Path(__file__).resolve().parents[1], os.environ["GITHUB_SHA"])
    receipt = assemble(args.output, args.package, source=os.environ["GITHUB_SHA"], run=int(os.environ["GITHUB_RUN_ID"]),
                       attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]), job=args.job, store=store)
    if not store:
        for env, field in (("RASTER_ARCHIVE_DIGEST", "archiveSha256"), ("RASTER_PACKAGE_ARCHIVE_DIGEST", "packageArchiveSha256")):
            digest = os.environ.get(env, "").removeprefix("sha256:")
            require(re.fullmatch(r"[0-9a-f]{64}", digest) is not None, f"missing uploaded digest: {env}")
            receipt[field] = digest
        print("NATIVE_REPLACEMENT_EVIDENCE " + json.dumps(receipt, separators=(",", ":")))


if __name__ == "__main__":
    main()
