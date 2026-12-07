import base64
import hashlib
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from PIL import Image

from tests.native_wpf_journey_consumer import COVER, FRAME, INITIAL, INVOKED, envelope, verify_screenshot


class WindowPixelOracleTests(unittest.TestCase):
    report = {"pid": 101, "hwnd": "200"}

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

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

    def test_launch_accepts_legacy_text_only_reply_but_not_conflicting_data(self):
        body = {"state": "running", "data": {"success": True}}
        reply = {"content": [{"type": "text", "text": json.dumps(body)}], "isError": False}
        self.assertEqual(envelope(reply), body)
        with self.assertRaisesRegex(ValueError, "conflicting"):
            envelope({**reply, "structuredContent": {"state": "idle"}})

    def test_error_with_pixels_does_not_count_as_refusal(self):
        reply = self.reply()
        reply["structuredContent"] = {"error": "stale"}
        with self.assertRaisesRegex(ValueError, "pixels"):
            envelope(reply, refused=True)
