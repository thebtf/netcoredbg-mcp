import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from . import native_clean_windows_payload as payload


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
