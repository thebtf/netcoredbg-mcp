import base64
import hashlib
import io
import json
import unittest

from PIL import Image

from tests.native_wpf_journey_consumer import COVER, FRAME, INITIAL, INVOKED, envelope, verify_png


class WindowPixelOracleTests(unittest.TestCase):
    report = {"pid": 101, "hwnd": "200"}

    def reply(self, color=INVOKED, *, solid=False, **extra) -> dict:
        buf = io.BytesIO()
        image = Image.new("RGB", (40, 30), color if solid else FRAME)
        image.paste(color, (6, 5, 34, 25))
        image.save(buf, format="PNG")
        raw = buf.getvalue()
        meta = {
            "width": 40,
            "height": 30,
            "process_id": 101,
            "hwnd": 200,
            "sha256": hashlib.sha256(raw).hexdigest(),
            **extra,
        }
        return {
            "content": [
                {"type": "image", "mimeType": "image/png", "data": base64.b64encode(raw).decode()},
                {"type": "text", "text": json.dumps(meta)},
            ]
        }

    def test_consumes_image_and_independent_target(self):
        reply = self.reply()
        self.assertEqual(
            verify_png(reply, self.report, INVOKED, (40, 30)),
            json.loads(reply["content"][1]["text"])["sha256"],
        )
        for change in [{"process_id": 102}, {"hwnd": 201}, {"sha256": "0" * 64}, {"height": 1}]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                verify_png(self.reply(**change), self.report, INVOKED, (40, 30))

    def test_same_metadata_cannot_substitute_old_or_foreign_pixels(self):
        for color in [INITIAL, COVER]:
            with self.subTest(color=color), self.assertRaisesRegex(ValueError, "visual state"):
                verify_png(self.reply(color), self.report, INVOKED, (40, 30))

    def test_solid_marker_or_cropped_whole_frame_is_refused(self):
        with self.assertRaisesRegex(ValueError, "window frame"):
            verify_png(self.reply(solid=True), self.report, INVOKED, (40, 30))
        with self.assertRaisesRegex(ValueError, "provenance"):
            verify_png(self.reply(), self.report, INVOKED, (640, 420))

    def test_error_with_pixels_does_not_count_as_refusal(self):
        reply = self.reply()
        reply["structuredContent"] = {"error": "stale"}
        with self.assertRaisesRegex(ValueError, "pixels"):
            envelope(reply, refused=True)
