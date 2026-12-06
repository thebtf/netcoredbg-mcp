from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

from .native_replacement_verify import HOST, TESTS, identity, load, missing_selector, source_deltas


class ProfileWitnessTests(unittest.TestCase):
    def test_reintroducing_or_reversing_selector_cannot_certify_a_missing_field(self):
        full = {
            "ui_find_element": {"inputSchema": {"properties": {"name": {}, "automation_id": {}}}}
        }
        restricted = {"ui_find_element": {"inputSchema": {"properties": {"automation_id": {}}}}}
        self.assertEqual(
            missing_selector(full, restricted), "/tools/ui_find_element/inputSchema/properties/name"
        )
        for left, right in ((full, full), (restricted, full), (full, {})):
            with (
                self.subTest(left=left, right=right),
                self.assertRaisesRegex(ValueError, "missing-selector witness changed"),
            ):
                missing_selector(left, right)


class InstalledIdentityTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.root = Path(self.home.name)
        self.sha = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=TESTS, text=True
        ).strip()

    def package(self, name, runtime):
        location = self.root / name
        with zipfile.ZipFile(location, "w") as archive:
            for file, content in (
                (HOST, b"apphost"),
                ("coreclr.dll", runtime),
                ("bridge/FlaUIBridge.exe", b"bridge"),
            ):
                archive.writestr(file, content)
        return location

    def stamp(self, archive, sha=None):
        return identity(archive, self.sha if sha is None else sha, "windows:test-image", 4, 1, 7)

    def test_runtime_replacement_changes_package_even_with_same_launcher(self):
        one = self.stamp(self.package("first.zip", b"first"))
        two = self.stamp(self.package("second.zip", b"second"))
        self.assertEqual(one["hostSha256"], hashlib.sha256(b"apphost").hexdigest())
        self.assertEqual(one["hostSha256"], two["hostSha256"])
        self.assertNotEqual(one["packageSha256"], two["packageSha256"])

    def test_candidate_only_does_not_attribute_the_historical_wheel_to_a_native_run(self):
        package = self.package("native.zip", b"runtime")
        paired = self.stamp(package)
        native = identity(package, self.sha, "windows:test-image", 4, 1, 7, paired=False)
        self.assertNotIn("wheelSha256", native)
        self.assertNotIn("referenceCommit", native)
        self.assertEqual(native["packageSha256"], paired["packageSha256"])
        self.assertEqual(native["hostSha256"], paired["hostSha256"])
        self.assertIn("wheelSha256", paired)

    def test_wrong_checkout_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "wrong source SHA"):
            self.stamp(self.package("bundle.zip", b"runtime"), "0" * 40)

    def test_duplicate_json_fields_do_not_override_original_verdict(self):
        path = self.root / "summary.json"
        path.write_text('{"status":"red","status":"green"}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
            load(path)
        path.write_text(json.dumps({"status": "red"}), encoding="utf-8")
        self.assertEqual(load(path), {"status": "red"})

    def test_delta_inventory_keeps_legacy_and_native_changes_distinct_from_proof(self):
        deltas = source_deltas(self.sha)
        contracts = {row["pr"] for row in deltas if row["maintainedContract"]}
        self.assertTrue({391, 493, 497, 498, 500, 501} <= contracts)
        self.assertFalse(any(row["qualified"] for row in deltas))
