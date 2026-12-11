import base64
import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from zipfile import ZipFile

from PIL import Image, ImageDraw

from .installed_python_reference import DIGEST
from .native_raster_receipt import ANNOTATION, CASES, CLICK, PAIRED_NEGATIVES, PROFILE_CALLS, SCREEN, RasterReplay, _documents, assemble


ARCHIVES = Path(os.environ["NCD036_RETAINED_RUNS"]) if "NCD036_RETAINED_RUNS" in os.environ else None


@unittest.skipUnless(ARCHIVES, "retained NCD-036 diagnostic archive directory not supplied")
class OriginalRasterReplayTests(unittest.TestCase):
    def original(self, run, artifact, digest, media=None, *, transform=None, prefix="", reference=False):
        assert ARCHIVES is not None
        path = ARCHIVES / f"{run}-1" / f"{artifact}.zip"
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)
        archive = ZipFile(path)
        self.addCleanup(archive.close)
        self.assertIsNone(archive.testzip())

        def read(name):
            data = archive.read(prefix + name)
            return transform(name, data) if transform else data

        return RasterReplay(read, archived_media=media, reference=reference)

    def test_original_virtualized_wheel_cannot_qualify_physical_geometry(self):
        replay = self.original("48203406387", "16237129444", "2d222f94e2814b07aca4a8fd20ad0a1fc21f1f890087121c7f65c1c6af58faf6",
                               prefix="evidence/reference/core/", reference=True)
        _, _, reply = replay.call("raw-with-null-crop", SCREEN)
        meta = json.loads(reply["result"]["content"][-1]["text"])
        self.assertEqual((meta["raw_width"], meta["raw_height"]), (640, 420))
        physical, _, dpi = replay.initial["geometry"]
        self.assertEqual((physical["right"] - physical["left"], physical["bottom"] - physical["top"], dpi),
                         (1920, 1260, 288))
        refusal = replay.refusal("raw-and-crop", SCREEN)
        args = refusal["request"]["params"]["arguments"]
        self.assertEqual(tuple(args[k] for k in ("crop_x", "crop_y", "crop_width", "crop_height")), (946, 621, 29, 19))
        self.assertIn("within image bounds", refusal["error"])
        self.assertNotIn("media", refusal)
        with self.assertRaisesRegex(ValueError, "96-DPI primary"):
            replay.core_display()

    def test_original_paired_core_retains_both_clicks_and_the_native_physical_crop(self):
        from .native_raster_receipt import _check_stage

        for side, dpi, raw_size, button_point in (
            ("reference", 96, [640, 420], (512, 567)),
            ("candidate", 288, [1920, 1260], (2144, 1141)),
        ):
            with self.subTest(side=side):
                replay = self.original("48206071455", "16237632945", "dd1aed2bbaeaf920469a4161ef874fbed47f6e53467573bd9f5fb49658819531",
                                       prefix=f"evidence/{side}/core/", reference=side == "reference")
                self.assertEqual(replay.core_display()["dpi"], dpi)
                self.assertEqual(_check_stage(replay, "raw-and-crop")["media"]["raw"]["size"], raw_size)
                for stage in PROFILE_CALLS[CLICK]:
                    click = _check_stage(replay, stage)
                    self.assertEqual([(p["screenX"], p["screenY"]) for p in click["packets"]], [button_point] * 2)
                self.assertEqual(replay.cleanup()["request"]["params"]["name"], "stop_debug")

    def test_original_core_reuse_binds_the_package_and_preserves_each_run(self):
        from . import native_raster_continuation as continuation
        from .native_raster_receipt import CANDIDATE_CORE, REFERENCE_CORE, _original_core

        assert ARCHIVES is not None
        path = ARCHIVES / "48206071455-1/16237632945.zip"
        with ZipFile(path) as original:
            stamp = continuation.original_stamp(original)
        current = dict(stamp, runId=782, jobId=183)
        bridge = stamp["bridgeSha256"]
        peers, topology = _original_core(path, current, bridge)
        self.assertEqual(set(peers["candidate"]), set(CANDIDATE_CORE))
        self.assertEqual(set(peers["reference"]), set(REFERENCE_CORE))
        self.assertEqual(peers["candidate"]["click-explicit-generation"]["directory"], "evidence/candidate/core")
        self.assertEqual(topology["archive"], continuation.ORIGINAL)
        for changed in (dict(current, packageSha256="a" * 64), dict(current, hostSha256="a" * 64),
                        dict(current, runId=stamp["runId"]), dict(current, jobId=stamp["jobId"])):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                _original_core(path, changed, bridge)
        with self.assertRaises(ValueError):
            _original_core(path, current, "a" * 64)

    def test_original_plain_formats_include_independently_decoded_jpeg_and_png(self):
        replay = self.original("47770633279", "16038680528", "d570397b97a104e7661e08cccebf306010c50e80525a3b0de3c76b325cd8fe98")
        for stage, codec, size in (("default", "WEBP", [640, 420]), ("narrow", "WEBP", [113, 74]),
                                   ("jpeg", "JPEG", [320, 210]), ("png", "PNG", [640, 420])):
            with self.subTest(stage=stage):
                media = replay.image(stage, SCREEN)["media"]
                self.assertEqual((media["hd"]["format"], media["preview"]["size"]), (codec, size))

    def test_original_default_width_and_lossless_crop(self):
        replay = self.original("47776881108", "16041046042", "5292812c308d1f5f0716948e3bccc0753bfee95d4d6ac87fccaad46cb68bf782", {
            "omitted-width": {"hd": "default.webp"},
            "raw-and-crop": {"hd": "cropped-capture.webp", "raw": "raw.png", "crop": "crop.png"},
        })
        self.assertEqual(replay.image("omitted-width", SCREEN)["media"]["preview"]["size"], [1568, 392])
        self.assertEqual(replay.image("raw-and-crop", SCREEN)["media"]["crop"]["size"], [29, 19])
        with self.assertRaisesRegex((KeyError, ValueError), "file inventory"):
            replay.refusal("failed-cohort-publication", SCREEN, inventory=True)

    def test_original_wrong_hwnd_has_no_pixels_but_size_mismatch_does(self):
        replay = self.original("47779629391", "16040574308", "51c391115124c3f88488d62573e50f017dbde582d556685e0bccdd5173409fe7")
        refused = replay.refusal("wrong-hwnd", SCREEN)
        self.assertNotIn("media", refused)
        preview = replay.image("size-only-mismatch-outside-crop", SCREEN, preview_only=True)
        self.assertEqual(list(preview["media"]), ["preview"])
        self.assertEqual(preview["media"]["preview"]["size"], [217, 142])

    def test_numbered_annotation_signed_action_and_stale_no_delivery(self):
        replay = self.original("47848644925", "16073960035", "d603bc1e6063092919cbe341b268e49282069f383c46dd1182c7e8a6e3c3c8aa", {
            "button-index": {"hd": "button-index-hd.png"},
        })
        self.assertEqual(replay.image("button-index", ANNOTATION)["media"]["hd"]["format"], "PNG")
        record = replay.click("click-published-mark", "button-index")
        self.assertEqual(record["dpi"], 96)
        self.assertEqual([(p["kind"], p["screenX"], p["clientX"]) for p in record["packets"]],
                         [("left-down", 224, 320), ("left-up", 224, 320)])
        self.assertIn("stale", replay.refusal("explicit-stale-generation", CLICK)["error"].lower())
        with self.assertRaisesRegex((AssertionError, ValueError), "non-unit DPI"):
            replay.click("click-published-mark", "button-index", non_unit_dpi=True)

    def test_original_annotation_profiles_cover_compact_full_and_root_layouts(self):
        replay = self.original("47833373472", "16064939117", "0edd535467d571f85a1ab8affad0526cb5185255f100879affc2096c57cbb6ab", {
            "compact-default": {"hd": "compact-default-hd.webp"},
            "full-reduced": {"hd": "full-reduced-hd.png"},
            "root-only": {"hd": "root-only-hd.jpeg"},
        })
        for stage, codec in (("compact-default", "WEBP"), ("full-reduced", "PNG"), ("root-only", "JPEG")):
            with self.subTest(stage=stage):
                self.assertEqual(replay.image(stage, ANNOTATION)["media"]["hd"]["format"], codec)

    def test_real_annotation_rejects_an_index_with_swapped_element_numbers(self):
        def transform(name, data):
            if name != "frames.json":
                return data
            frames = json.loads(data)
            for row in frames:
                payload = json.loads(row["text"])
                blocks = payload.get("result", {}).get("content", [])
                if row["direction"] != "received" or len(blocks) != 2 or blocks[-1]["type"] != "text":
                    continue
                meta = json.loads(blocks[-1]["text"])
                if meta.get("generation") != 2 or not isinstance(meta.get("elements"), list):
                    continue
                first, second, *_ = meta["elements"]
                first["id"], second["id"] = second["id"], first["id"]
                blocks[-1]["text"] = json.dumps(meta)
                if "structuredContent" in payload["result"]:
                    payload["result"]["structuredContent"] = meta
                row["text"] = json.dumps(payload)
            return json.dumps(frames).encode()

        replay = self.original("47833373472", "16064939117", "0edd535467d571f85a1ab8affad0526cb5185255f100879affc2096c57cbb6ab",
                               {"full-reduced": {"hd": "full-reduced-hd.png"}}, transform=transform)
        with self.assertRaisesRegex(ValueError, "element number"):
            replay.image("full-reduced", ANNOTATION)

    def test_changed_retained_raster_cannot_be_substituted(self):
        def transform(name, data):
            return data[:-1] + bytes([data[-1] ^ 1]) if name == "png.png" else data

        replay = self.original("47770633279", "16038680528", "d570397b97a104e7661e08cccebf306010c50e80525a3b0de3c76b325cd8fe98", transform=transform)
        with self.assertRaisesRegex((AssertionError, ValueError), "raster digest"):
            replay.image("png", SCREEN)


def display_receipt(stamp) -> dict[str, Any]:
    primary = dict(Name="primary", Primary=True, Left=0, Top=0, Right=1024, Bottom=768,
                   Dpi=96, ObserverError=None, ObserverCloseError=None, Interfaces=["primary-interface"], Hwnd=11)
    secondary = dict(primary, Name="secondary", Primary=False, Left=-3840, Right=0, Bottom=2160, Dpi=288,
                     Interfaces=[r"\\?\DISPLAY#NCDD031#owned"], Hwnd=12)
    publisher = dict(policy="guest-only-leaf", store=r"LocalMachine\TrustedPublisher", signerSha256="B" * 64,
                     presentBefore=False, addState="owned", presentAtStaging=True, removeState="removed",
                     presentAfter=False, baselineRestored=True)
    pnp = dict(instanceId=r"ROOT\MttVDD\owned", registerState="registered", started=True, publishedInf="oem12.inf",
               stage={"nativeStatus": "copied", "publishedInf": "oem12.inf"})
    # Snapshot order and observer HWNDs can change without changing the display layout.
    return dict(status="INSTALLED_RASTER_OBSERVED", mode="guest-publisher",
                runner=dict(sha=stamp["sourceSha"], runId=str(stamp["runId"]), attempt=str(stamp["attempt"]),
                            jobId=str(stamp["jobId"]), job="raster-qualification", environment="github-hosted",
                            architecture="X64"),
                before=[primary], during=[primary, secondary],
                afterRaster=[dict(secondary, Hwnd=24), dict(primary, Hwnd=25)], after=[dict(primary, Hwnd=26)],
                edid={"hardwareId": "NCDD031", "admission": "ADMITTED"}, pnp=pnp, publisher=publisher,
                cleanup=dict(status="completed", errors=[], deviceAbsent=True, packageAbsent=True, layoutRestored=True),
                stages=[dict(name=name, state=state, detail=detail) for name, state, detail in (
                    ("raster.installed-capture", "start", None), ("raster.installed-capture", "completed", None),
                    ("device.verify-absent", "absent", pnp["instanceId"]),
                    ("driver.inventory.before-cleanup", "exited", dict(state="exited", exitCode=0, processExited=True,
                                                                       stdout="", stdoutTruncated=False)),
                    ("publisher.restore", "completed", publisher),
                )])


class PreparedRasterTests(unittest.TestCase):
    def test_prepared_rows_use_paired_arguments_but_preserve_the_wheels_protected_limit(self):
        from .native_raster_receipt import _prepared_groups

        def record(tool, directory, **arguments):
            return {"request": {"params": {"name": tool, "arguments": arguments}}, "directory": directory}

        def core(side, hwnd):
            root = f"raw/{side}/core"
            return {
                "omitted-width": record(SCREEN, root),
                "narrow": record(SCREEN, root, max_width=113, format="webp"),
                "jpeg": record(SCREEN, root, max_width=320, format="jpeg"),
                "png": record(SCREEN, root, max_width=4096, format="png"),
                "raw-with-null-crop": record(SCREEN, root, evidence=True, crop_x=None, crop_y=None,
                                             crop_width=None, crop_height=None),
                "raw-and-crop": record(SCREEN, root, evidence=True, crop_x=120, crop_y=80, crop_width=29, crop_height=19),
                "matched-geometry": record(SCREEN, root, evidence=True, expected_hwnd=hwnd,
                                           expected_physical_width=640, expected_physical_height=420),
                "compact-default": record(ANNOTATION, root),
                "full-reduced": record(ANNOTATION, root, max_width=217, format="png", interactive_only=True),
                "root-only": record(ANNOTATION, root, compact=False, interactive_only=False, max_depth=0),
                "click-published-mark": record(CLICK, root, element_id=1),
                "click-explicit-generation": record(CLICK, root, element_id=1, generation=2),
            }

        actual, reference = core("candidate", 456), core("reference", 789)
        advertised = {side: {
            tool: (3, {key: {} for stage in stages for key in rows[stage]["request"]["params"]["arguments"]})
            for tool, stages in PROFILE_CALLS.items()
        } for side, rows in (("candidate", actual), ("reference", reference))}
        actual["protected-affinity"] = record(SCREEN, "raw/candidate/protected", compositor_fallback=True, expected_hwnd=888)
        advertised["candidate"][SCREEN][1]["compositor_fallback"] = {}
        peers = {"candidate": actual, "reference": reference}
        groups = _prepared_groups(peers, advertised)
        self.assertEqual({tool: len(rows) for tool, rows in groups.items()}, {SCREEN: 11, ANNOTATION: 6, CLICK: 3})
        screenshot, *options = groups[SCREEN]
        self.assertEqual(screenshot["actual"]["protected-affinity"]["directory"], "raw/candidate/protected")
        self.assertEqual(screenshot["reference"]["protected-affinity"]["catalogReplyId"], 3)
        self.assertNotIn("request", screenshot["reference"]["protected-affinity"])
        window = next(row for row in options if row["id"].endswith("/expected_hwnd"))
        self.assertEqual(set(window["actual"]), {"matched-geometry"})
        self.assertEqual(window["reference"]["matched-geometry"]["request"]["params"]["arguments"]["expected_hwnd"], 789)
        del reference["click-explicit-generation"]["request"]["params"]["arguments"]["generation"]
        with self.assertRaisesRegex(ValueError, "no paired original argument.*generation"):
            _prepared_groups(peers, advertised)

    def test_prepared_replay_reads_media_from_the_same_directory_as_its_summary(self):
        from unittest.mock import patch

        from .native_raster_receipt import _replay_locations

        stamp = {"runId": 31, "attempt": 1, "jobId": 92, "hostSha256": "host"}
        header = {"sourceSha": "a" * 40, "packageSha256": "package"}
        summary = {**stamp, "sha": header["sourceSha"], "packageSha256": "package",
                   "host_sha256": "host", "bridge_sha256": "bridge"}
        image = io.BytesIO()
        Image.new("RGB", (17, 23)).save(image, format="PNG")
        members = {
            "candidate/diagnostic/summary.json": json.dumps(summary).encode(),
            "reference/diagnostic/summary.json": json.dumps({**summary, "wheelSha256": DIGEST}).encode(),
            **{f"{side}/diagnostic/{name}": content
               for side in ("candidate", "reference")
               for name, content in (("observed.png", image.getvalue()),
                                     ("captures.json", b"[]"), ("frames.json", b"[]"))},
        }

        def check_stage(replay, _stage):
            with Image.open(io.BytesIO(replay.read("observed.png"))) as observed:
                return {"size": observed.size}

        with patch.object(RasterReplay, "cleanup", return_value=True), patch.multiple(
            "tests.native_raster_receipt", _prepared_process=lambda *_: None, _check_stage=check_stage,
        ):
            peers = _replay_locations(
                members.__getitem__, header, stamp, "bridge", None,
                {"candidate": {"diagnostic": ["sample"]}, "reference": {"diagnostic": ["sample"]}},
                catalogues={},
            )
        self.assertEqual(peers["candidate"]["sample"],
                         {"directory": "raw/candidate/diagnostic", "size": (17, 23), "cleanup": True})

    def test_prepared_replay_rejects_historical_core_and_substituted_display_observations(self):
        from .native_raster_receipt import REMAINING, replay_prepared_raster

        stamp = dict(card="NCD-006", platform="windows-x64", sourceSha="a" * 40, runId=31, attempt=1, jobId=92,
                     wheelSha256=DIGEST, bridgeSha256="b" * 64)
        displays = tuple(display_receipt(stamp)["during"])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root / "raw"
            raw.mkdir()
            for name, value in {"identity": stamp, "displays": displays,
                                "journeys": {"candidate": {k: list(v) for k, v in REMAINING.items()}, "reference": {}}}.items():
                (raw / f"{name}.json").write_text(json.dumps(value), encoding="utf-8")
            (root / "core-original.zip").touch()
            with self.assertRaisesRegex(ValueError, "every current journey"):
                replay_prepared_raster(root, stamp, displays)
            with self.assertRaisesRegex(ValueError, "wrong prepared raster identity"):
                replay_prepared_raster(root, dict(stamp, runId=32), displays)
            with self.assertRaisesRegex(ValueError, "displays changed"):
                replay_prepared_raster(root, stamp, (displays[0], dict(displays[1], Hwnd=21)))
            with self.assertRaisesRegex(ValueError, "independently observed raster displays"):
                replay_prepared_raster(root, stamp, json.dumps(displays))

    def test_protected_capture_replay_refuses_pixels_or_a_different_receiver(self):
        from copy import deepcopy

        from .native_raster_receipt import _check_stage, _prepared_process

        files = {key: dict(path=f"C:/staged/{name}", sha256=hashlib.sha256(name.encode()).hexdigest())
                 for key, name in (("host", "NetCoreDbg.Mcp.Stateless.exe"), ("bridge", "FlaUIBridge.exe"),
                                   ("fixture", "ProviderAttachFixture.dll"), ("fixtureHost", "ProviderAttachFixture.exe"),
                                   ("runtime", "dotnet.exe"), ("adapter", "netcoredbg.exe"),
                                   ("calibration", "WpfSmokeApp.dll"), ("calibrationHost", "WpfSmokeApp.exe"))}
        stamp = dict(card="NCD-006", runId=31, inputs=files)
        summary: dict[str, Any] = dict(stamp, host_sha256=files["host"]["sha256"], bridge_sha256=files["bridge"]["sha256"],
                       fixture_sha256=files["fixture"]["sha256"], debugger_sha256=files["adapter"]["sha256"],
                       calibration_fixture_sha256=files["calibration"]["sha256"], controlledTransport=False,
                       natural_eof=True, processExit=dict(pid=100, exitCode=0, tailBytes=0, survivors=[]))
        witness = {"target": dict(pid=101, hwnd=456, session=1, birth=212.1, image=files["calibrationHost"]["path"]),
                   "cover": dict(pid=102, hwnd=789, session=1, birth=211.5, image=files["fixtureHost"]["path"]),
                   "session": 1, "hostPid": 100, "affinity": 0x11}
        refusal = {"error": "Capture policy forbids this window.", "code": "PHYSICAL_CAPTURE_PROVENANCE_UNAVAILABLE"}
        bounds = dict(left=0, top=0, right=150, bottom=160)
        sample = dict(stage="protected-affinity", requestId=5, window=dict(hwnd=456, pid=101), cover=dict(hwnd=789, pid=102),
                      geometry=[bounds, {}, 96], covered=True, affinity=0x11, refusal=refusal,
                      before=witness, after=deepcopy(witness), filesBefore=[], filesAfter=[],
                      foregroundBefore=789, foregroundAfter=789, foregroundEvents=[])
        arguments = dict(evidence=True, compositor_fallback=True, expected_hwnd=456,
                         expected_physical_width=150, expected_physical_height=160)
        start = dict(program=files["calibration"]["path"], pre_build=False, stop_at_entry=False,
                     env={"NETCOREDBG_TEST_CAPTURE_CALIBRATION": "compositor-protected"})

        def verify(*, row=sample, args=arguments, body=refusal, extra=(), identity=summary, launch=start):
            stop = dict(stage="stop", requestId=6, pid=101, filesBefore=[], filesAfter=[], survivors=[])
            frames = []
            for ident, tool, fields, result, blocks in (
                (4, "start_debug", launch, {"data": {"success": True}}, ()),
                (5, SCREEN, args, body, extra),
                (6, "stop_debug", {}, {"state": "idle"}, ()),
            ):
                frames.extend(({"direction": "sent", "text": json.dumps(
                    {"id": ident, "method": "tools/call", "params": {"name": tool, "arguments": fields}})},
                    {"direction": "received", "text": json.dumps({"id": ident, "result": {"content": [
                        {"type": "text", "text": json.dumps(result)}, *blocks]}})}))
            members = {name: json.dumps(value).encode() for name, value in (
                ("captures.json", [row, stop]), ("frames.json", frames), ("summary.json", identity))}
            replay = RasterReplay(members.__getitem__)
            replay.cleanup(expect_retained=False)
            _prepared_process(replay, identity, stamp, "candidate", "protected", ("protected-affinity",))
            return _check_stage(replay, "protected-affinity")

        self.assertEqual(verify()["reply"]["id"], 5)
        foreign = dict(witness, target=dict(witness["target"], session=2))
        wrong_image = dict(witness, cover=dict(witness["cover"], image=files["calibrationHost"]["path"]))
        for mutation in (
            dict(args=dict(arguments, expected_hwnd=789)),
            dict(launch=dict(start, program=files["fixture"]["path"])),
            dict(row=dict(sample, before=foreign, after=foreign)),
            dict(row=dict(sample, before=wrong_image, after=wrong_image)),
            dict(row=dict(sample, after=dict(witness, target=dict(witness["target"], birth=220.1)))),
            dict(row=dict(sample, filesAfter=["protected.png"])),
            dict(body=dict(refusal, preview_base64="forbidden pixels")),
            dict(extra=({"type": "image", "mimeType": "image/webp", "data": "YQ=="},)),
            dict(identity=dict(summary, processExit=dict(summary["processExit"], survivors=[101]))),
            dict(identity=dict(summary, runId=30)),
        ):
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                verify(**mutation)


class HostedRasterAdmissionTests(unittest.TestCase):
    def test_continuation_rejects_overlapping_and_incomplete_journeys_before_replay(self):
        from .native_raster_receipt import REMAINING, _replay_locations

        plan = {key: list(stages) for key, stages in REMAINING.items()}
        prior = {"candidate": {}, "reference": {}}
        variants = (dict(plan, core=["omitted-width"]), {key: value for key, value in plan.items() if key != "affinity"},
                    dict(plan, affinity=["protected-affinity"]))
        for invalid in variants:
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "wrong remaining-only raster journeys"):
                _replay_locations(None, {}, {}, "", None, {"candidate": invalid, "reference": {}}, prior=prior)

    def test_wrong_window_refusal_requires_the_actual_foreign_identity(self):
        from .native_raster_receipt import _check_stage

        bounds = {"left": 0, "top": 0, "right": 100, "bottom": 90}
        target = {"hwnd": "24", "pid": 300, "processStartTicks": "400"}
        cover = {"hwnd": "25", "pid": 301, "processStartTicks": "401"}
        reply = {"id": 5, "result": {"content": [
            {"type": "text", "text": '{"error":"Physical target does not match expected HWND"}'},
        ]}}

        def replay(hwnd):
            args = {"evidence": True, "expected_hwnd": hwnd, "expected_physical_width": 100,
                    "expected_physical_height": 90}
            request = {"id": 5, "method": "tools/call", "params": {"name": SCREEN, "arguments": args}}
            row = {"stage": "wrong-hwnd", "requestId": 5, "window": target, "geometry": [bounds, {}, 96],
                   "filesBefore": {}, "filesAfter": {}}
            frames = [{"direction": kind, "text": json.dumps(frame)} for kind, frame in
                      (("sent", request), ("received", reply))]
            members = {"captures.json": json.dumps([{"stage": "initial", "cover": cover}, row]).encode(),
                       "frames.json": json.dumps(frames).encode()}
            return _check_stage(RasterReplay(members.__getitem__), "wrong-hwnd")

        self.assertEqual(replay(25)["reply"]["id"], 5)
        for hwnd in (0, 24, 26):
            with self.subTest(hwnd=hwnd), self.assertRaises(ValueError):
                replay(hwnd)

    def test_same_window_overlay_requires_original_top_level_hit_and_refusal(self):
        from .native_raster_receipt import _check_stage

        button = {"left": 20, "top": 35, "right": 70, "bottom": 70}

        def receiver(hwnd, pid):
            identity = {"hwnd": hwnd, "pid": pid, "processStartTicks": "400"}
            return {**identity, "invokeCount": 0, "annotationOverlayClicks": 0,
                    "pointer": {**identity, "seq": 1, "buttonClicks": 0, "lastSequence": 0, "packets": [], "dropped": 0}}

        def replay(before_hit, after_hit, error):
            target = {**receiver("24", 300), "annotationGeometry": {"button": button}, "annotationOverlay": button,
                      "annotationOverlayReceivesCenter": True}
            cover = receiver("25", 301)
            args = {"element_id": 1, "generation": 4}
            request = {"id": 5, "method": "tools/call", "params": {"name": CLICK, "arguments": args}}
            reply = {"id": 5, "result": {"content": [{"type": "text", "text": json.dumps({"error": error})}]}}
            row = {"stage": "same-bounds-different-receiver", "requestId": 5, "before": target, "after": dict(target, pointer=dict(target["pointer"], seq=2)),
                   "foreignBefore": cover, "foreignAfter": dict(cover, pointer=dict(cover["pointer"], seq=2)), "filesBefore": {}, "filesAfter": {},
                   "foregroundBefore": 24, "foregroundAfter": 24, "hitBefore": before_hit, "hitAfter": after_hit}
            frames = [{"direction": kind, "text": json.dumps(frame)} for kind, frame in
                      (("sent", request), ("received", reply))]
            members = {"captures.json": json.dumps([row]).encode(), "frames.json": json.dumps(frames).encode()}
            return _check_stage(RasterReplay(members.__getitem__), "same-bounds-different-receiver")

        message = "Annotated receiver changed"
        self.assertEqual(replay([24, 300], [24, 300], message)["reply"]["id"], 5)
        for before, after, reply in (([25, 301], [24, 300], message), ([24, 300], [25, 301], message),
                                     ([24, 300], [24, 300], "Visible receiver is not the original window")):
            with self.subTest(before=before, after=after, reply=reply), self.assertRaises(ValueError):
                replay(before, after, reply)

    def test_published_index_requires_post_click_marker_in_both_images(self):
        initial, invoked = (36, 59, 225), (26, 196, 86)
        bounds = {"left": 0, "top": 0, "right": 100, "bottom": 90}
        button = {"left": 20, "top": 35, "right": 70, "bottom": 70}

        def encode(marker, fmt):
            with Image.new("RGB", (100, 90), marker) as picture:
                ImageDraw.Draw(picture).rectangle(tuple(button.values()), outline="red")
                with io.BytesIO() as output:
                    picture.save(output, format=fmt, lossless=True)
                    return output.getvalue()

        def replay(stage, preview_color, hd_color):
            args = {"compact": False, "format": "png"}
            preview, hd = encode(preview_color, "WEBP"), encode(hd_color, "PNG")
            target = {"hwnd": "24", "pid": 300, "annotationGeometry": {"button": button}}
            row = {"stage": stage, "requestId": 5, "window": target, "geometry": [bounds, {}, 96],
                   "media": {"hd": "annotation.png"}}
            meta = {"width": 100, "height": 90, "preview_width": 100, "format": "png", "hd_path": "annotation.png",
                    "generation": 4, "element_count": 1, "elements": [{"id": 1, "automationId": "nativeBindingAction"}],
                    "sha256": hashlib.sha256(hd).hexdigest()}
            request = {"id": 5, "method": "tools/call", "params": {"name": ANNOTATION, "arguments": args}}
            reply = {"id": 5, "result": {"content": [
                {"type": "image", "mimeType": "image/webp", "data": base64.b64encode(preview).decode()},
                {"type": "text", "text": json.dumps(meta)},
            ]}}
            frames = [{"direction": kind, "text": json.dumps(frame)} for kind, frame in
                      (("sent", request), ("received", reply))]
            members = {"captures.json": json.dumps([row]).encode(), "frames.json": json.dumps(frames).encode(),
                       "annotation.png": hd}
            return RasterReplay(members.__getitem__, reference=True).image(stage, ANNOTATION)

        replay("published-index", invoked, invoked)
        replay("explicit-index", initial, initial)
        for preview_color, hd_color in ((initial, invoked), (invoked, initial), (initial, initial)):
            with self.subTest(preview=preview_color, hd=hd_color), self.assertRaisesRegex(ValueError, "visual state"):
                replay("published-index", preview_color, hd_color)
        with self.assertRaisesRegex(ValueError, "visual state"):
            replay("explicit-index", invoked, invoked)

    def test_prepared_inputs_refuse_different_jobs_and_changed_binary_bytes(self):
        from unittest.mock import patch

        from . import native_raster_qualification as qualification
        from .installed_python_reference import WHEEL

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            relative_paths = (
                "packages/netcoredbg-mcp-native-windows-x64.zip",
                "work/installed-native/NetCoreDbg.Mcp.Stateless.exe", "work/installed-native/bridge/FlaUIBridge.exe",
                "work/stock/netcoredbg/netcoredbg.exe", "work/fixture/ProviderAttachFixture.dll", f"work/{WHEEL}",
                "work/installed-reference/env/Scripts/netcoredbg-mcp.exe", "work/frozen-bridge/FlaUIBridge.exe",
                "work/controlled/TypedBitBltFallbackBridgeHost.exe", "work/controlled/TypedBitBltFallbackBridgeHost.dll",
                "work/controlled/FlaUIBridge.dll", "work/calibration/WpfSmokeApp.dll",
            )
            for relative in relative_paths:
                target = root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(relative.encode())
            stamp = dict(sourceSha="a" * 40, runId=31, attempt=1, jobId=92)
            wheel_digest = hashlib.sha256(f"work/{WHEEL}".encode()).hexdigest()
            with patch.object(qualification, "DIGEST", wheel_digest):
                files, digests = qualification.prepared_inputs(root, None)
                manifest = root / "work/prepared.json"
                manifest.write_text(json.dumps({"job": stamp, "sha256": digests}), encoding="utf-8")
                prepared, _ = qualification.load_prepared(root, stamp)
                self.assertEqual(prepared["host"], root / relative_paths[1])
                self.assertEqual(prepared["adapter"], root / relative_paths[3])
                for change in (dict(sourceSha="b" * 40), dict(runId=32), dict(attempt=2), dict(jobId=93)):
                    with self.subTest(other_job=change), self.assertRaisesRegex(ValueError, "different hosted job"):
                        qualification.load_prepared(root, {**stamp, **change})
                for role in ("host", "bridge", "controlledBridgeAssembly", "calibration", "package"):
                    target = files[role]
                    original = target.read_bytes()
                    target.write_bytes(b"different bytes under the same path")
                    with self.subTest(changed=role), self.assertRaisesRegex(ValueError, "inputs changed"):
                        qualification.load_prepared(root, stamp)
                    target.write_bytes(original)
                files["controlled"].unlink()
                with self.assertRaisesRegex(ValueError, "missing or relocated"):
                    qualification.load_prepared(root, stamp)

    def test_display_evidence_binds_actual_samples_and_cleanup_to_the_raster_job(self):
        from .native_raster_receipt import _display_evidence

        stamp = dict(sourceSha="a" * 40, runId=31, attempt=2, jobId=92)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            original = display_receipt(stamp)
            (output / "active-topology.json").write_text(json.dumps(original["during"]), encoding="utf-8")
            path = output / "ncd-031-display-topology.json"
            path.write_text(json.dumps(original), encoding="utf-8")
            self.assertEqual(_display_evidence(output, stamp), (
                {"bounds": {"left": -3840, "top": 0, "right": 0, "bottom": 2160}, "dpi": 288},
                {"path": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()},
            ))

            for label, invalidate in (
                ("historical source", lambda row: row["runner"].update(sha="c" * 40)),
                ("foreign run", lambda row: row["runner"].update(runId="32")),
                ("foreign attempt", lambda row: row["runner"].update(attempt="1")),
                ("foreign job ID", lambda row: row["runner"].update(jobId="93")),
                ("foreign job key", lambda row: row["runner"].update(job="parity")),
                ("pointer status", lambda row: row.update(status="INSTALLED_CLICK_OBSERVED")),
                ("not admitted", lambda row: row["edid"].update(admission="PARTIAL")),
                ("same geometry, swapped device", lambda row: row["afterRaster"][0].update(
                    Interfaces=[r"\\?\DISPLAY#NCDD031#foreign"])),
                ("duplicate display name", lambda row: row["afterRaster"][0].update(Name="primary")),
                ("unchanged layout claim with different bounds", lambda row: row["afterRaster"][0].update(Top=1)),
                ("baseline replaced", lambda row: row["after"][0].update(Interfaces=["foreign"])),
                ("inventory not restored", lambda row: row["after"].append(row["during"][1])),
                ("malformed layout", lambda row: row.update(afterRaster="not a sample")),
                ("dead observer", lambda row: row["afterRaster"][0].update(Hwnd=0)),
                ("observer did not close", lambda row: row["after"][0].update(ObserverCloseError=1400)),
                ("missing cleanup", lambda row: row.pop("cleanup")),
                ("unknown cleanup", lambda row: row["cleanup"].update(status="unknown")),
                ("reported cleanup error", lambda row: row["cleanup"].update(errors=["device still present"])),
                ("device retained", lambda row: row["cleanup"].update(deviceAbsent=False)),
                ("package retained", lambda row: row["cleanup"].update(packageAbsent=1)),
                ("publisher retained", lambda row: row["publisher"].update(presentAfter=True)),
                ("foreign package", lambda row: row["pnp"]["stage"].update(publishedInf="oem13.inf")),
                ("missing package observation", lambda row: row["stages"].pop(3)),
                ("package still in final inventory", lambda row: row["stages"][3]["detail"].update(
                    stdout="Published Name: oem12.inf\r\nOriginal Name: MttVDD.inf")),
                ("truncated final package inventory", lambda row: row["stages"][3]["detail"].update(stdoutTruncated=True)),
                ("wrong device removal", lambda row: row["stages"][2].update(detail=r"ROOT\MttVDD\foreign")),
                ("cleanup before capture", lambda row: row["stages"].insert(0, row["stages"].pop(2))),
                ("duplicate capture", lambda row: row["stages"].append(row["stages"][1])),
                ("malformed stage", lambda row: row["stages"].append(None)),
            ):
                with self.subTest(label=label):
                    row = json.loads(json.dumps(original))
                    invalidate(row)
                    path.write_text(json.dumps(row), encoding="utf-8")
                    with self.assertRaises((AssertionError, ValueError)):
                        _display_evidence(output, stamp)

            removed_package = json.loads(json.dumps(original))
            inventory = removed_package["stages"][3]["detail"]
            removed_package["stages"][4:4] = [
                dict(name="driver.delete", state="start", detail={"arguments": ["/delete-driver", "oem12.inf"]}),
                dict(name="driver.delete", state="exited", detail={**inventory, "stdout": "Driver package deleted."}),
                dict(name="driver.inventory.after-cleanup", state="exited", detail=dict(inventory)),
            ]
            inventory["stdout"] = "Published Name: oem12.inf\r\nOriginal Name: MttVDD.inf"
            path.write_text(json.dumps(removed_package), encoding="utf-8")
            self.assertEqual(_display_evidence(output, stamp)[0]["dpi"], 288)
            removed_package["stages"][4]["detail"]["arguments"][1] = "oem13.inf"
            path.write_text(json.dumps(removed_package), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "missing exact driver deletion"):
                _display_evidence(output, stamp)

            path.write_text(json.dumps(original), encoding="utf-8")
            original["during"][1]["Interfaces"] = [r"\\?\DISPLAY#NCDD031#foreign"]
            (output / "active-topology.json").write_text(json.dumps(original["during"]), encoding="utf-8")
            with self.assertRaisesRegex((AssertionError, ValueError), "active attestation"):
                _display_evidence(output, stamp)

            path.write_text("{", encoding="utf-8")
            with self.assertRaises(ValueError):
                _display_evidence(output, stamp)


    def test_geometry_requires_real_non_unit_dpi_and_default_width_sentinel(self):
        from .native_raster_qualification import geometry_admission

        bounds = {"left": -400, "right": 1700, "top": 250, "bottom": 775}
        geometry_admission((bounds, {}, 120), {"pointer": {"dpi": 120}})
        for dpi, packet_dpi in ((96, 96), (120, 96), (0, 0)):
            with self.subTest(dpi=dpi, packet_dpi=packet_dpi):
                with self.assertRaisesRegex((AssertionError, ValueError), "non-unit DPI"):
                    geometry_admission((bounds, {}, dpi), {"pointer": {"dpi": packet_dpi}})
        with self.assertRaisesRegex((AssertionError, ValueError), "default-width sentinel"):
            geometry_admission(({**bounds, "right": 1168}, {}, 120), {"pointer": {"dpi": 120}})

    def test_core_placement_requires_the_attested_secondary_and_original_receivers(self):
        from .native_raster_receipt import live_secondary, placed_receiver

        primary = dict(Name="primary", Primary=True, Left=0, Top=0, Right=1024, Bottom=768,
                       Dpi=96, ObserverError=None, ObserverCloseError=None)
        secondary = dict(Name="owned", Primary=False, Left=1024, Top=0, Right=4864, Bottom=2160,
                         Dpi=288, ObserverError=None, ObserverCloseError=None)
        self.assertEqual(live_secondary(json.dumps([primary, secondary])), {
            "bounds": {"left": 1024, "top": 0, "right": 4864, "bottom": 2160}, "dpi": 288,
        })
        for invalid in (None, "not-json", json.dumps([primary]), json.dumps([primary, dict(secondary, Dpi=96)]),
                        json.dumps([primary, dict(secondary, Left=0, Right=3840)]),
                        json.dumps([primary, dict(secondary, ObserverError="could not sample HWND")])):
            with self.subTest(topology=invalid), self.assertRaises((AssertionError, ValueError)):
                live_secondary(invalid)

        display = live_secondary(json.dumps([primary, dict(secondary, Left=-3840, Right=0)]))
        origin = dict(hwnd="24", pid=300, processStartTicks="400")
        original = {**origin, "pointer": {**origin, "dpi": 96}}
        button = dict(left=-2850, top=1000, right=-2200, bottom=1100)
        moved = {**origin, "pointer": {**origin, "dpi": 288}, "annotationGeometry": {"button": button}}
        bounds = dict(left=-3680, top=160, right=-1760, bottom=1420)
        geometry = (bounds, {}, 288)
        self.assertTrue(placed_receiver(original, moved, geometry, display, marked=True))
        for invalid in (
            dict(moved, hwnd="99"), dict(moved, processStartTicks="401"), dict(moved, pointer=original["pointer"]),
            dict(moved, annotationGeometry={"button": dict(button, left=1200, right=1800)}),
        ):
            with self.subTest(receiver=invalid):
                self.assertFalse(placed_receiver(original, invalid, geometry, display, marked=True))
        self.assertFalse(placed_receiver(original, moved, (dict(bounds, left=-4000), {}, 288), display, marked=True))
        self.assertFalse(placed_receiver(original, moved, (bounds, {}, 96), display, marked=True))

        foreign = dict(hwnd="25", pid=301, processStartTicks="401")
        cover = {**foreign, "pointer": {**foreign, "dpi": 288}}
        cover_geometry = (dict(bounds, left=-2850, right=-930), {}, 288)
        initial = {"stage": "initial", "covered": True, "window": moved, "geometry": geometry, "cover": cover,
                   "secondaryDisplay": display, "originalWindow": original, "originalCover": foreign,
                   "coverGeometry": cover_geometry}

        def replay_initial(row, *, reference=False):
            members = {"captures.json": json.dumps([row]).encode(), "frames.json": b"[]"}
            return RasterReplay(members.__getitem__, reference=reference).core_display()

        self.assertEqual(replay_initial(initial), display)
        with self.assertRaisesRegex(ValueError, "96-DPI primary"):
            replay_initial(initial, reference=True)
        primary_display = {"bounds": {"left": 0, "top": 0, "right": 1024, "bottom": 768}, "dpi": 96}
        primary_bounds = {"left": 192, "top": 240, "right": 832, "bottom": 660}
        primary_geo = (primary_bounds, {}, 96)
        primary_btn = {"left": 402, "top": 548, "right": 622, "bottom": 582}
        primary_target = {**original, "annotationGeometry": {"button": primary_btn}}
        primary_cover = dict(foreign, pointer={**foreign, "dpi": 96})
        primary_row = dict(initial, window=primary_target, cover=primary_cover, coverGeometry=primary_geo,
                           geometry=primary_geo, primaryDisplay=primary_display)
        del primary_row["secondaryDisplay"]
        self.assertEqual(replay_initial(primary_row, reference=True), primary_display)
        with self.assertRaisesRegex(ValueError, "288-DPI secondary"):
            replay_initial(primary_row)
        for invalid in (dict(initial, cover=moved, originalCover=original),
                        dict(initial, coverGeometry=(dict(cover_geometry[0], right=2), {}, 288))):
            with self.subTest(cover=invalid["coverGeometry"]), self.assertRaises((AssertionError, ValueError)):
                replay_initial(invalid)

    def test_unknown_affinity_requires_original_policy_attempt_without_capture(self):
        from .native_raster_receipt import _check_stage

        args = {"evidence": True, "compositor_fallback": True}
        request = {"id": 5, "method": "tools/call", "params": {"name": SCREEN, "arguments": args}}
        refusal = {"id": 5, "result": {"content": [{"type": "text", "text": '{"error":"Capture policy unavailable"}'}]}}
        def receiver(hwnd, pid, seq):
            origin = {"hwnd": hwnd, "pid": pid, "processStartTicks": "300"}
            return {**origin, "invokeCount": 0, "pointer": {**origin, "seq": seq, "buttonClicks": 0,
                    "lastSequence": 0, "packets": [], "dropped": 0}}
        row = {"stage": "unknown-affinity", "requestId": 5, "arguments": args, "affinityReadSucceeded": False,
               "nativeAttempts": [], "filesBefore": {}, "filesAfter": {}, "foregroundBefore": 100,
               "foregroundAfter": 100, "foregroundEvents": [],
               "before": receiver("100", 200, 11), "after": receiver("100", 200, 12),
               "foreignBefore": receiver("101", 201, 11), "foreignAfter": receiver("101", 201, 12)}
        members = {"captures.json": json.dumps([row]).encode(), "frames.json": json.dumps([
            {"direction": "sent", "text": json.dumps(request)}, {"direction": "received", "text": json.dumps(refusal)}
        ]).encode(), "controlled-affinity.log": b"policy-unknown\n"}
        accepted = _check_stage(RasterReplay(members.__getitem__), "unknown-affinity")
        self.assertEqual(accepted["reply"]["id"], 5)
        for trace in (b"policy-protected\n", b"policy-unknown\nprimary\n"):
            with self.subTest(trace=trace):
                members["controlled-affinity.log"] = trace
                with self.assertRaisesRegex((AssertionError, ValueError), "controlled unknown affinity"):
                    _check_stage(RasterReplay(members.__getitem__), "unknown-affinity")

    def test_frozen_index_only_credits_paired_calls_with_the_actual_option(self):
        slots = {
            SCREEN: set("format max_width evidence crop_x crop_y crop_width crop_height expected_hwnd "
                        "expected_physical_width expected_physical_height".split()),
            ANNOTATION: set("compact format interactive_only max_depth max_width".split()),
            CLICK: {"element_id", "generation"},
        }

        def observation(stage, keys):
            return {"request": {"params": {"arguments": {key: 1 for key in keys}}}, "witness": stage}

        paired = {stage: observation(stage, slots[tool]) for tool, stages in PROFILE_CALLS.items() for stage in stages}
        paired.update({stage: observation(stage, ()) for stage in PAIRED_NEGATIVES})
        candidate = {**{stage: observation(stage, ()) for stage in CASES["AC-036-2"]}, **paired}
        candidate["stock-compositor-frame"] = observation("stock-compositor-frame", {"compositor_fallback"})
        header = {"sourceSha": "a" * 40, "packageSha256": "b" * 64, "card": "NCD-036", "platform": "windows-x64"}
        stamp = {**header, "runId": 31, "attempt": 2, "jobId": 92}
        docs, receipt = _documents(header, stamp, {"candidate": candidate, "reference": paired}, "candidate.zip")
        ids = {row["id"] for row in docs["profiles.json"]["rows"]}
        expected = {f"tool:{tool}{tail}" for tool, fields in slots.items() for tail in ("", *(f"/{k}" for k in fields))}
        self.assertEqual(ids, expected)
        self.assertEqual(len(ids), 20)
        self.assertEqual({row["id"] for row in receipt["cases"]}, {"AC-036-1", "AC-036-2"})
        for case in (*receipt["cases"], *docs["profiles.json"]["rows"]):
            trace = docs[case["source"]]
            self.assertEqual({key: trace[key] for key in header}, header)
            self.assertEqual(trace["records"][0]["id"], case["id"])
        from . import native_raster_continuation as continuation
        from .native_raster_receipt import CANDIDATE_CORE

        core = continuation.original_source()
        prior = {stage: dict(row, archive=continuation.ORIGINAL) for stage, row in paired.items()}
        current = {stage: dict(row, archive=continuation.ORIGINAL) if stage in CANDIDATE_CORE else row
                   for stage, row in candidate.items()}
        docs, receipt = _documents(header, stamp, {"candidate": current, "reference": prior}, "candidate.zip")
        self.assertEqual(receipt["sources"]["core"], core)
        self.assertEqual(receipt["sources"]["continuation"]["sourceSha"], stamp["sourceSha"])
        core_trace = docs["traces/AC-036-1.json"]
        self.assertEqual(core_trace["sourceSha"], core["sourceSha"])
        self.assertEqual(core_trace["runId"], core["runId"])
        self.assertEqual(core_trace["sources"], ["core"])
        mixed_trace = docs["traces/AC-036-2.json"]
        self.assertNotIn("sourceSha", mixed_trace)
        self.assertEqual(mixed_trace["sources"], ["continuation", "core"])
        actual = mixed_trace["records"][0]["actual"]
        self.assertEqual(actual["wrong-hwnd"]["evidenceSource"], "core")
        self.assertEqual(actual["unknown-affinity"]["evidenceSource"], "continuation")
        self.assertNotIn("archive", actual["unknown-affinity"])
        for stage in PROFILE_CALLS[CLICK]:
            paired[stage] = observation(stage, {"element_id"})
        with self.assertRaisesRegex((AssertionError, ValueError), "missing observed frozen option ui_click_annotated/generation"):
            _documents(header, stamp, {"candidate": candidate, "reference": paired}, "candidate.zip")

    def test_relabelled_journey_is_rejected_even_with_current_package_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            package = output / "netcoredbg-mcp-native-windows-x64.zip"
            with ZipFile(package, "w") as archive:
                archive.writestr("NetCoreDbg.Mcp.Stateless.exe", b"package apphost")
                archive.writestr("bridge/FlaUIBridge.exe", b"stock bridge")

            def write(name, value):
                (output / name).write_text(json.dumps(value), encoding="utf-8")

            source = "a" * 40
            host = hashlib.sha256(b"package apphost").hexdigest()
            stamp = {"card": "NCD-036", "platform": "windows-x64", "sourceSha": source,
                     "packageSha256": hashlib.sha256(package.read_bytes()).hexdigest(),
                     "hostSha256": host, "runId": 31, "attempt": 2, "jobId": 92}
            write("identity.json", {**stamp, "bridgeSha256": hashlib.sha256(b"stock bridge").hexdigest(), "wheelSha256": DIGEST})
            write("journeys.json", {"candidate": {"copy": ["omitted-width"]}})
            (output / "candidate/copy").mkdir(parents=True)
            write("candidate/copy/captures.json", [])
            write("candidate/copy/frames.json", [])
            write("candidate/copy/summary.json", {"sha": source, "host_sha256": host, "runId": 30, "attempt": 2, "jobId": 92})
            with self.assertRaisesRegex((AssertionError, ValueError), "missing final display receipt"):
                assemble(output, package, source=source, run=31, attempt=2, job=92, store=True)
            topology = display_receipt(stamp)
            write("ncd-031-display-topology.json", topology)
            write("active-topology.json", topology["during"])
            with self.assertRaisesRegex((AssertionError, ValueError), "historical capture"):
                assemble(output, package, source=source, run=31, attempt=2, job=92, store=True)
            self.assertFalse((output / "qualification.json").exists())
