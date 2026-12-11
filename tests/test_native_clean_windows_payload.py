import hashlib
import json
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from . import native_clean_windows_payload as payload


class LooseFixtureTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.archive = root / "observer.zip"
        self.published = root / "published"
        self.fixture = self.published / "fixture"
        self.fixture.mkdir(parents=True)
        self.destination = root / "staged"
        self.config = json.dumps({"runtimeOptions": {"includedFrameworks": [
            {"name": name, "version": payload.FRAMEWORK}
            for name in ("Microsoft.NETCore.App", "Microsoft.WindowsDesktop.App")
        ]}}).encode()
        self.assembly = f"{payload.FIXTURE}.dll"
        self.runtimeconfig = f"{payload.FIXTURE}.runtimeconfig.json"
        self.apphost = f"{payload.FIXTURE}.exe"
        self.deps = f"{payload.FIXTURE}.deps.json"
        self.original = {self.assembly: b"original WPF assembly", self.runtimeconfig: self.config,
                         self.deps: b"bundled dependencies"}
        entries = bytearray()
        image = bytearray(8) + payload.BUNDLE_MARKER
        for name, data in self.original.items():
            entries.extend(struct.pack("<QQQB", len(image), len(data), 0, 1))
            entries.extend(bytes((len(name),)) + name.encode())
            image.extend(data)
        struct.pack_into("<Q", image, 0, len(image))
        image.extend(struct.pack("<III", 6, 0, len(self.original)) + b"\x01x" + bytes(40) + entries)
        with ZipFile(self.archive, "w") as upload:
            upload.writestr(f"fixture/{self.apphost}", image)
            upload.writestr("fixture/original.pdb", b"original symbols")
        (self.published / "publish-sdk.txt").write_text(payload.SDK, encoding="utf-8")
        self.source_sha = "a" * 40
        prefix = b"Windows x64 loose apphost ProductVersion"
        self.generated_apphost = prefix + self.source_sha.encode("utf-16-le")
        self.canonical_apphost = prefix + payload.ORIGINAL_FIXTURE_SOURCE_SHA.encode("utf-16-le")
        profile = {self.apphost: self.canonical_apphost, self.deps: b"loose dependencies",
                   "hostfxr.dll": b"local pinned runtime"}
        for name, data in {**self.original, "original.pdb": b"different symbols",
                           self.assembly: b"different build path", **profile,
                           self.apphost: self.generated_apphost}.items():
            (self.fixture / name).write_bytes(data)
        self.enterContext(patch.multiple(
            payload, ORIGINAL_FIXTURE_UPLOAD_SHA256=hashlib.sha256(self.archive.read_bytes()).hexdigest(),
            ORIGINAL_SINGLE_FILE_SHA256=hashlib.sha256(image).hexdigest(),
            LOOSE_PROFILE={name: hashlib.sha256(data).hexdigest() for name, data in profile.items()},
            APPHOST_REVISION_OFFSET=len(prefix),
        ))

    def stage(self):
        return payload.stage_loose_fixture(
            self.archive, self.published, self.destination, source_sha=self.source_sha
        )

    def test_loose_fixture_keeps_the_original_receiver_and_symbols(self):
        receipt = self.stage()
        self.assertEqual(
            receipt["publishedApphostSha256"], hashlib.sha256(self.generated_apphost).hexdigest()
        )
        self.assertEqual({f.name: f.read_bytes() for f in self.destination.iterdir()}, {
            **self.original, self.apphost: self.canonical_apphost, self.deps: b"loose dependencies",
            "hostfxr.dll": b"local pinned runtime", "original.pdb": b"original symbols",
        })

    def test_loose_fixture_refuses_repacked_original(self):
        with self.archive.open("ab") as stream:
            stream.write(b"changed outer archive")
        with self.assertRaisesRegex(ValueError, "observer upload SHA-256 mismatch"):
            self.stage()

    def test_loose_fixture_refuses_wrong_inner_apphost(self):
        with patch.object(payload, "ORIGINAL_SINGLE_FILE_SHA256", "0" * 64):
            with self.assertRaisesRegex(ValueError, "single-file apphost SHA-256 mismatch"):
                self.stage()

    def test_loose_fixture_refuses_apphost_from_different_source_revision(self):
        with self.assertRaisesRegex(ValueError, "ProductVersion"):
            payload.stage_loose_fixture(
                self.archive, self.published, self.destination, source_sha="b" * 40
            )
        self.assertFalse(self.destination.exists())

    def test_loose_fixture_refuses_changed_sdk_runtime_or_apphost(self):
        changed_apphost = b"!" + self.generated_apphost[1:]
        for path, replacement, claim in (
            (self.published / "publish-sdk.txt", b"different", "pinned SDK"),
            (self.fixture / self.runtimeconfig, b"different", "runtime configuration differs"),
            (self.fixture / self.apphost, changed_apphost, "packing SHA-256 mismatch"),
        ):
            with self.subTest(path=path.name):
                original = path.read_bytes()
                path.write_bytes(replacement)
                with self.assertRaisesRegex(ValueError, claim):
                    self.stage()
                self.assertFalse(self.destination.exists())
                path.write_bytes(original)
        (self.fixture / "foreign.dll").touch()
        with self.assertRaisesRegex(ValueError, "publish file set differs"):
            self.stage()


class CleanWindowsPackageTests(unittest.TestCase):
    def stage(self, source, upload_sha, candidate_sha, destination):
        with patch.multiple(payload, UPLOAD_SHA256=upload_sha, CANDIDATE_SHA256=candidate_sha):
            payload.stage_candidate(source, destination)

    def test_checked_copy_preserves_candidate_zip(self):
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            candidate = b"native archive bytes"
            archive = work / "upload.zip"
            with ZipFile(archive, "w") as wrapper:
                wrapper.writestr("candidate.zip", candidate)
            upload_sha = hashlib.sha256(archive.read_bytes()).hexdigest()
            candidate_sha = hashlib.sha256(candidate).hexdigest()
            self.stage(archive, upload_sha, candidate_sha, work)
            self.assertEqual((work / "candidate.zip").read_bytes(), candidate)
            self.assertEqual((work / "candidate.sha256").read_text(), candidate_sha + "\n")

    def test_unrecognized_upload_is_not_staged(self):
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            archive = work / "upload.zip"
            with ZipFile(archive, "w") as wrapper:
                wrapper.writestr("candidate.zip", b"nonapproved upload")
            with self.assertRaisesRegex(ValueError, "upload SHA-256 mismatch"):
                self.stage(archive, "0" * 64, "0" * 64, work)
            self.assertFalse((work / "candidate.zip").exists())
            self.assertFalse((work / "candidate.sha256").exists())

    def test_wrong_inner_digest_does_not_get_accepted_identity(self):
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            archive = work / "upload.zip"
            with ZipFile(archive, "w") as wrapper:
                wrapper.writestr("candidate.zip", b"unexpected package")
            upload_sha = hashlib.sha256(archive.read_bytes()).hexdigest()
            with self.assertRaisesRegex(ValueError, "Installed Windows package SHA-256 mismatch"):
                self.stage(archive, upload_sha, "0" * 64, work)
            self.assertFalse((work / "candidate.sha256").exists())
