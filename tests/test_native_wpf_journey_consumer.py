import base64
import hashlib
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from PIL import Image, ImageDraw

from tests.native_wpf_journey_consumer import (
    COVER, FRAME, INITIAL, INVOKED, compositor_response, envelope, verify_lossless_evidence, verify_screenshot,
    retained_raster, verify_annotation_pixels, verify_target_comparison,
)


class WindowPixelOracleTests(unittest.TestCase):
    report = {"pid": 101, "hwnd": "200"}

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    @unittest.skipUnless(os.name == "nt", "Windows extended paths")
    def test_long_retained_file_preserves_inventory_path_and_reports_missing_file(self):
        directory = self.root / ("session-" + "s" * 90)
        directory.mkdir()
        path = directory / ("r" * 200 + ".png")
        extended = Path("\\\\?\\" + str(path))
        extended.write_bytes(b"retained")
        try:
            from tests.native_raster_qualification import inventory
            from tests.native_wpf_journey_consumer import retained_files
            self.assertEqual(retained_files(self.root), {path})
            self.assertEqual(retained_raster(str(path), self.root, "PNG"), (path, b"retained"))
            self.assertEqual(inventory(self.root), {path.relative_to(self.root).as_posix(): hashlib.sha256(b"retained").hexdigest()})
        finally:
            extended.unlink()
        with self.assertRaises(FileNotFoundError):
            retained_raster(str(path), self.root, "PNG")

    def test_retained_file_cannot_escape_through_linked_directory(self):
        session = self.root / "session"
        session.mkdir()
        (self.root / "outside.png").write_bytes(b"outside")
        link = session / "redirect"
        try:
            link.symlink_to(self.root, target_is_directory=True)
        except OSError as error:
            if getattr(error, "winerror", None) == 1314:
                self.skipTest("Windows symlink privilege unavailable")
            raise
        with self.assertRaises(ValueError):
            retained_raster(link / "outside.png", session, "PNG")

    def reply(self, color=INVOKED, *, solid=False, preview_color=INVOKED, encoding="PNG", **extra) -> dict:
        def raster(marker, codec):
            with io.BytesIO() as buf:
                image = Image.new("RGB", (40, 30), marker if solid else FRAME)
                image.paste(marker, (6, 5, 34, 25))
                image.save(buf, format=codec)
                return buf.getvalue()

        hd = raster(color, encoding)
        preview = raster(preview_color, "WEBP")
        path = self.root / f"capture.{encoding.lower()}"
        path.write_bytes(hd)
        meta = {
            "width": 40, "height": 30, "preview_width": 40,
            "process_id": 101, "hwnd": 200, "evidence_grade": "preview_only",
            "hd_path": str(path), "format": encoding.lower(),
            "sha256": hashlib.sha256(hd).hexdigest(),
            "preview_sha256": hashlib.sha256(preview).hexdigest(),
            **extra,
        }
        return {
            "content": [
                {"type": "image", "mimeType": "image/webp", "data": base64.b64encode(preview).decode()},
                {"type": "text", "text": json.dumps(meta)},
            ]
        }

    def verify(self, result, size=(40, 30), *, encoding="PNG", max_width=1568):
        return verify_screenshot(result, self.report, INVOKED, size, self.root, encoding, max_width)

    def test_usable_printwindow_explains_why_wgc_was_not_reached_and_archives_preview(self):
        reply = self.reply(
            method="PrintWindow", width=800, height=600, variance=0.028606,
            capture_metadata={"raw_raster": {"raster_source": "PrintWindow", "bounds_source": "GetWindowRect"}},
        )
        row = {"stage": "physical-window-size-is-not-frame-size", "geometry": ({"left": 180}, {}, 96)}
        path = self.root / "physical-window-size-is-not-frame-size-preview.webp"

        with self.assertRaises(ValueError) as error:
            compositor_response(reply, row, self.root)

        message = str(error.exception)
        for field in ("PrintWindow", "GetWindowRect", "0.028606", "800", "600", "180", path.name):
            self.assertIn(field, message)
        self.assertEqual(path.read_bytes(), base64.b64decode(reply["content"][0]["data"]))

    def test_wgc_receipt_accepts_either_guarded_primary_failure_and_rejects_other_reasons(self):
        for fields in (
            {"fallback_reason": "printwindow_failed"},
            {"fallback_reason": "probable_black_printwindow", "printwindow_variance": 0.0,
             "printwindow_classification": "probable_black_discarded"},
        ):
            with self.subTest(fields=fields):
                reply = self.reply(method="WindowsGraphicsCapture", compositor={"frame_time_ticks": 1})
                block = reply["content"][1]
                block["text"] = json.dumps({**json.loads(block["text"]), **fields})
                metadata, _ = compositor_response(reply, {"stage": "capture", "geometry": ({}, {}, 96)}, None)
                self.assertEqual(metadata["fallback_reason"], fields["fallback_reason"])
        reply = self.reply(method="WindowsGraphicsCapture", compositor={"frame_time_ticks": 1},
                           fallback_reason="probable_black_printwindow")
        with self.assertRaisesRegex(ValueError, "missing or probable-black PrintWindow"):
            compositor_response(reply, {"stage": "capture", "geometry": ({}, {}, 96)}, None)

    def test_consumes_both_images_and_independent_target(self):
        for encoding in ["PNG", "JPEG", "WEBP"]:
            with self.subTest(encoding=encoding):
                reply = self.reply(encoding=encoding)
                digest, path = self.verify(reply, (80, 60), encoding=encoding, max_width=40)
                self.assertEqual(digest, hashlib.sha256(path.read_bytes()).hexdigest())
        for change in [{"process_id": 102}, {"hwnd": 201}, {"sha256": "0" * 64},
                       {"preview_sha256": "0" * 64}, {"height": 1}]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.verify(self.reply(**change))

    def test_configured_webp_hd_must_not_reuse_inline_preview(self):
        reply = self.reply(encoding="WEBP")
        with self.assertRaisesRegex(ValueError, "reused the independent inline preview"):
            verify_screenshot(reply, self.report, INVOKED, (40, 30), self.root, "WEBP", distinct_hd=True)

        path = self.root / "capture.webp"
        with Image.open(path) as original:
            image = original.copy()
        image.save(path, format="WEBP", quality=42)
        meta = json.loads(reply["content"][1]["text"])
        meta["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        reply["content"][1]["text"] = json.dumps(meta)
        verify_screenshot(reply, self.report, INVOKED, (40, 30), self.root, "WEBP", distinct_hd=True)

    def test_same_metadata_cannot_substitute_old_or_foreign_pixels(self):
        for color in [INITIAL, COVER]:
            with self.subTest(color=color):
                with self.assertRaisesRegex(ValueError, "visual state"):
                    self.verify(self.reply(color))
                with self.assertRaisesRegex(ValueError, "visual state"):
                    self.verify(self.reply(preview_color=color))

    def test_solid_marker_or_cropped_whole_frame_is_refused(self):
        with self.assertRaisesRegex(ValueError, "window frame"):
            self.verify(self.reply(solid=True))
        with self.assertRaisesRegex(ValueError, "does not describe"):
            self.verify(self.reply(), (640, 420))

    def test_crop_oracle_requires_the_exact_edge_with_alpha_and_all_retained_members(self):
        raw = Image.new("RGBA", (40, 30), (*FRAME, 255))
        raw.paste((*INITIAL, 255), (6, 5, 34, 25))
        raw.putpixel((6, 8), (*INITIAL, 113))
        raw_path = self.root / "raw.png"
        raw.save(raw_path)
        x, y, width, height = rect = (4, 7, 6, 9)
        crop = raw.crop((x, y, x + width, y + height))
        crop_path = self.root / "crop.png"
        crop.save(crop_path)
        bounds = dict(left=-7, top=12, right=33, bottom=42)
        client = dict(left=0, top=0, right=40, bottom=30)
        meta = {
            "method": "PrintWindow", "flags": 2, "window_bounds": bounds, "client_rect": client, "dpi": 120,
            "capture_metadata": {"method": "PrintWindow", "hwnd": 200, "client_rect": client, "dpi": 120,
                                 "dpi_scale": 1.25, "physical_width": 40, "physical_height": 30,
                                 "logical_width": 32, "logical_height": 24},
            "retention": "stop_cleanup_or_stale_gc_after_4h", "target_comparability": {"status": "UNASSERTED"},
            "raw_path": str(raw_path), "raw_sha256": hashlib.sha256(raw_path.read_bytes()).hexdigest(),
            "raw_mime": "image/png", "raw_width": 40, "raw_height": 30,
            "crop_path": str(crop_path), "crop_sha256": hashlib.sha256(crop_path.read_bytes()).hexdigest(),
            "crop_rect": dict(x=x, y=y, width=width, height=height), "crop_width": width, "crop_height": height,
        }

        def verify():
            reply = {"content": [{"type": "image"}, {"type": "text", "text": json.dumps(meta)}]}
            return verify_lossless_evidence(reply, self.report, (bounds, client, 120), self.root, rect)

        self.assertEqual(verify(), (raw_path, crop_path))
        crop.putpixel((2, 1), (*INITIAL, 255))
        crop.save(crop_path)
        meta["crop_sha256"] = hashlib.sha256(crop_path.read_bytes()).hexdigest()
        with self.assertRaisesRegex(ValueError, "crop differs"):
            verify()
        crop_path.unlink()
        with self.assertRaises(FileNotFoundError):
            verify()

    def test_geometry_mismatch_oracle_rejects_claimed_dimensions_and_retained_artifacts(self):
        expected = dict(hwnd=200, width=45, height=35, unit="physical_px", coordinate_space="raw_raster")
        actual = dict(hwnd=200, width=40, height=30, unit="physical_px", coordinate_space="window",
                      bounds_source="GetWindowRect")
        receipt = dict(expected=expected, actual=actual, mismatch_fields=["width", "height"],
                       code="PHYSICAL_CAPTURE_MISMATCH")
        meta = {
            "physical_target": dict(receipt, status="mismatch"),
            "target_comparability": dict(receipt, status="MISMATCH"),
        }

        def verify(response):
            verify_target_comparison(response, self.report, (40, 30), (45, 35))

        verify(meta)
        for response in (
            {**meta, "hd_path": "image.jpeg"},
            {**meta, "physical_target": dict(receipt, status="mismatch", mismatch_fields=["height", "width"])},
            {**meta, "target_comparability": dict(receipt, status="MISMATCH", actual=expected)},
            {**meta, "capture_metadata": {"raw_raster": {"width": 40, "height": 30}}},
        ):
            with self.subTest(response=response), self.assertRaises(ValueError):
                verify(response)

    def test_launch_accepts_legacy_text_only_reply_but_not_conflicting_data(self):
        body = {"state": "running", "data": {"success": True}}
        reply = {"content": [{"type": "text", "text": json.dumps(body)}], "isError": False}
        self.assertEqual(envelope(reply), body)
        with self.assertRaisesRegex(ValueError, "conflicting"):
            envelope({**reply, "structuredContent": {"state": "idle"}})

    def test_annotation_oracle_refuses_swapped_or_overwritten_badges(self):
        size = (100, 90)
        box = (22, 40, 70, 65)
        glyphs = (('.#.', '##.', '.#.', '.#.', '.#.', '.#.', '.#.'),
                  ('###', '..#', '..#', '.#.', '#..', '#..', '###'))

        def verify(order):
            picture = Image.new("RGB", size, INITIAL)
            draw = ImageDraw.Draw(picture)
            draw.rectangle(box, outline="red")
            for left, number in zip((22, 36), order):
                draw.rectangle((left, 25, left + 9, 39), fill="red")
                for y, row in enumerate(glyphs[number - 1], 29):
                    for x, value in enumerate(row, left + 3):
                        if value == '#':
                            draw.point((x, y), fill="white")
            output = io.BytesIO()
            picture.save(output, format="PNG")
            verify_annotation_pixels(output.getvalue(), "PNG", size, [(1, box), (2, box)], marked=True)

        verify((1, 2))
        with self.assertRaisesRegex(ValueError, "does not show element number 1"):
            verify((2, 1))
        with self.assertRaisesRegex(ValueError, "missing or overlapping number badges"):
            verify((2,))

    def test_error_with_pixels_does_not_count_as_refusal(self):
        reply = self.reply()
        reply["structuredContent"] = {"error": "stale"}
        with self.assertRaisesRegex(ValueError, "pixels"):
            envelope(reply, refused=True)
