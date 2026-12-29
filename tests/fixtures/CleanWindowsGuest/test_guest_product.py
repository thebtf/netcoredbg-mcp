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
        arm = "a" * 32
        condition = {"jsonpath": "$.arm", "expected": arm}
        armed = {"path": target, "automationId": "SmokeInvoke", "arm": arm, "invokeCount": 0, "pointerCount": 0,
                 "publication": "armed", "writeError": None, "callbackUtcTicks": None, "publicationUtcTicks": None}
        published = {**armed, "invokeCount": 1, "publication": "published", "callbackUtcTicks": "639039000010000000",
                     "publicationUtcTicks": "639039000010001000"}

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
            "effect-plan.json": plan("effect", {"action": effect_request, "settle": {"idle_ms": 0}, "probes": [
                {"kind": "app_diagnostics", "phase": "after", "name": "receiver-publication", "wait_json": {
                    "path": target, "timeout_ms": 4000, "poll_interval_ms": 40, "condition": condition}},
                {"kind": "file.json", "phase": "after", "jsonpath": "$.pid", "expected": fixture["pid"], "path": target}]}),
            "receiver-effect-armed.json": {"smokeControls": armed},
            "receiver-effect-settled.json": {"smokeControls": published},
            "receiver-exit.json": {"smokeControls": dict(published)},
            "held-file-check.json": {"runId": "held-id", "path": absent, "existedAfterStop": False, "receiver": fixture},
            "smoke-effect.json": {"pid": fixture["pid"], "processStartTicks": fixture["startTicks"], "arm": arm,
                                  "invokeCount": 1, "pointerCount": 0},
        }
        held = admission("held", "held-id")
        stop = clean("held-id", lifecycle_status="STOPPED")
        observed = {"path": target, "matched_path": target, "observed": True, "timeout_ms": 4000, "polls": 2,
                    "condition": {**condition, "value": arm, "matched": True}}
        final = clean("effect-id", status="PASS", action_count=1, cases=[{"id": "effect", "status": "PASS", "transitions": [{
            "id": "effect", "status": "PASS", "actions": [{"kind": "ui.invoke", "status": "PASS", "delivery": "Completed",
                "input_policy": {"no_global_input": True}, "input_classification": "APP_DISPATCH_SAFE", "operator_isolated": True,
                "physical_fallback_attempted": False,
                "selector": selector}],
            "probes": {"after": [{"kind": "app_diagnostics", "name": "receiver-publication", "status": "PASS",
                                  "value": {"wait_json": observed}},
                                 {"kind": "file.json", "status": "PASS", "resolved_path": target, "value": fixture["pid"]}]},
        }]}])
        active = {"run_id": "held-id", "final": False, "event_cursor": {"sources": {"app_diagnostics": {"entry_count": 1}}}}
        tail = {"events": [{"run_id": "held-id", "kind": kind} for kind in ("started", "stop_requested", "stopped")]}
        args = [{}] * 6 + [{"plan_path": str(workspace / "held.json")}] + [{"run_id": "held-id"}] * 4 + [
            {"plan_path": str(workspace / "effect.json")}, {"run_id": "effect-id", "timeout_ms": 10000}, {"run_id": "effect-id"}]
        waited = {"run_id": "effect-id", "final": True, "status": "PASS", "result": {"action_count": 1}}
        results = [{}] * 5 + [held, active, stop, dict(stop), tail, admission("effect", "effect-id"), waited, final]

        def verify():
            with patch.object(product, "read_observation", side_effect=lambda path: documents[path.name]):
                return product.require_file_plans(workspace, workspace, fixture, args, results, 8, held)

        self.assertEqual(("held-id", "effect-id"), verify())
        action = final["cases"][0]["transitions"][0]["actions"][0]
        for document, key, wrong in (
            (action, "physical_fallback_attempted", True), (final, "final", False), (stop, "run_id", "another-run"),
            (documents["smoke-effect.json"], "processStartTicks", "999"),
            (documents["smoke-effect.json"], "arm", "b" * 32), (armed, "path", absent),
            (published, "pointerCount", 1), (documents["receiver-exit.json"]["smokeControls"], "invokeCount", 2),
            (observed, "matched_path", absent), (observed["condition"], "matched", False),
            (final["cases"][0]["transitions"][0]["probes"], "after",
             list(reversed(final["cases"][0]["transitions"][0]["probes"]["after"]))),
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

    def test_module_evidence_covers_every_audited_bridge_lifetime(self):
        workspace = PureWindowsPath(r"C:\owned\client")
        paths = {"client": PureWindowsPath(r"E:\payload\client\CleanWindowsMcpProbe.exe"),
                 "host": workspace / "installed/NetCoreDbg.Mcp.Stateless.exe",
                 "fixture": workspace / "fixture/CleanWindowsReceiver.exe",
                 "stock": workspace / "stock/netcoredbg.exe", "bridge": workspace / "installed/bridge/FlaUIBridge.exe"}
        hashes = {role: str(index) * 64 for index, role in enumerate(("client", "peer", "fixture", "stock", "bridge"), 1)}
        runtime = "f" * 64
        staged = {path: {"sha256": digest} for path, digest in (
            ("client/CleanWindowsMcpProbe.exe", hashes["client"]), ("client/coreclr.dll", runtime),
            ("fixture/CleanWindowsReceiver.exe", hashes["fixture"]), ("fixture/coreclr.dll", runtime),
            ("stock/netcoredbg.exe", hashes["stock"]))}
        members = {"NetCoreDbg.Mcp.Stateless.exe": hashes["peer"], "coreclr.dll": runtime,
                   "bridge/FlaUIBridge.exe": hashes["bridge"]}
        births = (("client", 3372, 577, "32"), ("peer", 6944, 607, "33"), ("stock", 3280, 609, "34"),
                  ("fixture", 3860, 614, "35"), ("bridge", 6008, 615, "36"),
                  ("bridge", 4992, 620, "37"), ("bridge", 4220, 624, "38"))
        processes, known, retired, snapshots = {}, {}, [], []
        for role, pid, record, second in births:
            exe = paths["host" if role == "peer" else role]
            started = f"2026-12-13T02:24:{second}.0000000Z"
            ended = f"2026-12-13T02:24:{second}.8000000Z"
            born = product.windows_ticks(started)
            process = {"pid": pid, "sessionId": 1, "imagePath": str(exe), "startTicks": str(born)}
            managed = role in ("client", "peer", "fixture")
            if managed:
                processes[role], known[role] = process, record
            retired.append({"startRecordId": record, "pid": pid, "image": str(exe),
                            "startedUtc": started, "exitedUtc": ended})
            snapshots.append({"role": role, "process": process, "imageSha256": hashes[role],
                              "modules": [str(exe), str(exe.parent / "coreclr.dll")] if managed else [str(exe)],
                              "runtimeSha256": runtime if managed else None,
                              "firstObservedTicks": str(born + 1_000_000), "lastObservedTicks": str(born + 4_000_000)})

        def verify(rows):
            with patch.object(product, "read_observation", return_value={"snapshots": rows, "errors": []}):
                return product.require_live_modules(workspace, paths, processes, staged, members, retired, known)

        self.assertEqual(verify(snapshots)["bridge"], [615, 620, 624])
        with self.assertRaisesRegex(RuntimeError, "every audited bridge"):
            verify(snapshots[:-1])
        with self.assertRaisesRegex(RuntimeError, "duplicated"):
            verify([*snapshots, snapshots[-1]])
        bridge = snapshots[-1]
        last = str(product.windows_ticks(retired[-1]["exitedUtc"]) + 1)
        with self.assertRaisesRegex(RuntimeError, "inside an audited lifetime"):
            verify([*snapshots[:-1], {**bridge, "lastObservedTicks": last}])
        with self.assertRaisesRegex(RuntimeError, "interpreter"):
            verify([*snapshots[:-1], {**bridge, "modules": [*bridge["modules"], r"C:\foreign\python313.dll"]}])

    def test_module_failure_preserves_successful_wire_plans_and_process_retirement(self):
        workspace = PureWindowsPath(r"C:\owned\client")
        evidence = {"candidate": {}, "media": {"payload_files": {}}}
        retired = [{"startRecordId": 577, "status": "0x0"}]
        with (patch.object(product, "require_wire", return_value=([], [], 0, {}, True)),
              patch.object(product, "require_file_plans", return_value=("held-id", "effect-id")),
              patch.object(product, "require_installed_members", return_value={}),
              patch.object(product, "require_retirement", return_value=(retired, {"client": 577})),
              patch.object(product, "require_live_modules", side_effect=RuntimeError("missing bridge evidence"))):
            with self.assertRaisesRegex(RuntimeError, "missing bridge evidence"):
                product.require_product_journey(workspace, {"workspace": workspace}, {"fixture": {}}, evidence,
                                                historical_launch_only=True)
        self.assertEqual(evidence["windows_product_journey"], {
            "heldRunId": "held-id", "effectRunId": "effect-id", "cancelReplyObserved": True, "retiredProcesses": retired,
            "loadedModules": {"status": "unverified", "error": "missing bridge evidence"},
        })
