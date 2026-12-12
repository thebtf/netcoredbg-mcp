"""Focused negative controls for expanded guest evidence admission."""

import hashlib
import json
from pathlib import PureWindowsPath
from unittest import TestCase
from unittest.mock import patch

from tests import native_clean_windows_product as product


class TestGuestProductEvidence(TestCase):
    def test_file_plan_requires_protected_effect_and_owned_terminal_run(self):
        workspace = PureWindowsPath(r"C:\owned\client")
        target = str(workspace / "oracle/smoke-effect.json")
        absent = str(workspace / "oracle/never-published.json")
        fixture = {"pid": 7700, "startTicks": "639039000000000000"}
        selector = {"automation_id": "SmokeInvoke", "root_id": "ScopedRoot"}
        effect_request = {"kind": "ui.invoke", "selector": selector}

        def plan(label, transition):
            return {"schema": "netcoredbg.runtime_smoke.v2", "name": label, "input_policy": {"no_global_input": True},
                    "cases": [{"id": label, "transitions": [{"id": label, **transition}]}]}

        def admission(label, run):
            return {"run_id": run, "final": False, "validation": {"can_run": True, "plan_source": {
                "kind": "file", "format": "json", "path": str(workspace / (label + ".json"))}}}

        def clean(run, **rest):
            return {"run_id": run, "final": True, "cleanup": {"status": "PASS", "failures": []}, **rest}

        documents = {
            "held-plan.json": plan("held", {"probes": [{"kind": "app_diagnostics", "wait_json": {"path": absent}}]}),
            "effect-plan.json": plan("effect", {"action": effect_request, "probes": [{"kind": "file.json",
                "phase": "after", "jsonpath": "$.pid", "expected": fixture["pid"], "path": target}]}),
            "held-file-check.json": {"runId": "held-id", "path": absent, "existedAfterStop": False, "receiver": fixture},
            "smoke-effect.json": {"pid": fixture["pid"], "processStartTicks": fixture["startTicks"], "invokeCount": 1,
                                  "pointerCount": 0},
        }
        held = admission("held", "held-id")
        stop = clean("held-id", lifecycle_status="STOPPED")
        final = clean("effect-id", status="PASS", cases=[{"id": "effect", "status": "PASS", "transitions": [{
            "id": "effect", "status": "PASS", "actions": [{"kind": "ui.invoke", "status": "PASS", "delivery": "Completed",
                "input_policy": {"no_global_input": True}, "input_classification": "APP_DISPATCH_SAFE", "operator_isolated": True,
                "physical_fallback_attempted": False}],
            "probes": {"after": [{"kind": "file.json", "status": "PASS", "resolved_path": target, "value": fixture["pid"]}]},
        }]}])
        active = {"run_id": "held-id", "final": False, "event_cursor": {"sources": {"app_diagnostics": {"entry_count": 1}}}}
        tail = {"events": [{"run_id": "held-id", "kind": kind} for kind in ("started", "stop_requested", "stopped")]}
        args = [{}] * 6 + [{"plan_path": str(workspace / "held.json")}] + [{"run_id": "held-id"}] * 4 + [
            {"plan_path": str(workspace / "effect.json")}, {"run_id": "effect-id", "timeout_ms": 10000}, {"run_id": "effect-id"}]
        waited = {"run_id": "effect-id", "final": True, "status": "PASS"}
        results = [{}] * 5 + [held, active, stop, dict(stop), tail, admission("effect", "effect-id"), waited, final]

        def verify():
            with patch.object(product, "read_observation", side_effect=lambda path: documents[path.name]):
                return product.require_file_plans(workspace, workspace, fixture, args, results, 8, held)

        self.assertEqual(("held-id", "effect-id"), verify())
        action = final["cases"][0]["transitions"][0]["actions"][0]
        for document, key, wrong in (
            (action, "physical_fallback_attempted", True), (final, "final", False), (stop, "run_id", "another-run"),
            (documents["smoke-effect.json"], "processStartTicks", "999"),
            (documents["held-file-check.json"], "existedAfterStop", True),
        ):
            with self.subTest(field=key):
                previous = document[key]
                document[key] = wrong
                try:
                    with self.assertRaises(RuntimeError):
                        verify()
                finally:
                    document[key] = previous

    def test_registered_map_detects_changes_outside_required_members(self):
        members = {"NetCoreDbg.Mcp.Stateless.exe": "1" * 64, "coreclr.dll": "2" * 64, "other.dll": "3" * 64}
        identity = {"hostSha256": members["NetCoreDbg.Mcp.Stateless.exe"],
                    "packageMembers": {"coreclr.dll": members["coreclr.dll"]},
                    "payloadSha256": hashlib.sha256(json.dumps(members, sort_keys=True,
                        separators=(",", ":")).encode()).hexdigest()}
        with patch.object(product, "read_observation", return_value=members):
            self.assertEqual(members, product.require_installed_members(PureWindowsPath("C:/owned"), identity))
        substituted = dict(members)
        substituted["other.dll"] = "4" * 64
        with patch.object(product, "read_observation", return_value=substituted):
            with self.assertRaisesRegex(RuntimeError, "entire registered candidate"):
                product.require_installed_members(PureWindowsPath("C:/owned"), identity)
