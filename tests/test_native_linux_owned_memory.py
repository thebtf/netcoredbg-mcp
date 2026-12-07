"""Data-only controls for the installed Linux startup discriminator."""

import unittest
from copy import deepcopy

from tests.native_linux_owned_memory import (
    nested_metric_plan,
    require_metric_wire,
    require_nested_result,
    require_threshold_result,
    stock_configuration_outcome,
)


class StockConfigurationTests(unittest.TestCase):
    def test_stock_refusal_cannot_echo_app_input(self):
        reply = {"command": "configurationDone", "success": False,
                 "message": "Failed command 'configurationDone' : 0x80004005"}
        self.assertEqual(stock_configuration_outcome(reply),
                         {"accepted": False, "hresult": "0x80004005"})
        reply["message"] += " /home/private/target"
        self.assertEqual(stock_configuration_outcome(reply), {"accepted": False})

    def test_malformed_response_is_not_a_refusal(self):
        with self.assertRaisesRegex(ValueError, "Malformed stock configuration response"):
            stock_configuration_outcome({"command": "configurationDone", "success": 0})


class RemainingMemoryTests(unittest.TestCase):
    def require_wire(self, plan, *, nested_pid=None, invalid=None):
        frames = []
        for request_id, tool, sent_plan in ((14, "runtime_smoke_validate_plan", plan),
                                            (15, "run_runtime_smoke", invalid if invalid is not None else plan)):
            frames += [{"direction": "sent", "id": request_id, "method": "tools/call",
                        "params": {"name": tool, "arguments": {"plan": sent_plan}}},
                       {"direction": "received", "id": request_id, "result": {}}]
        require_metric_wire(frames, {"plan": plan, "validationRequestId": 14, "runRequestId": 15},
                            nested_pid=nested_pid)

    def test_threshold_witness_rejects_metric_hidden_in_actual_run_request(self):
        plan = {"metrics_thresholds": {"working_set_delta_mb": {"max": 16}}}
        self.require_wire(plan)
        invalid = {**plan, "cases": [{"diagnostics": {"sources": [{"probe": {"kind": "process.metric"}}]}}]}
        with self.assertRaisesRegex(ValueError, "explicit process.metric"):
            self.require_wire(plan, invalid=invalid)

    def test_nested_witness_requires_one_source_at_the_nested_path(self):
        pid = 317
        plan = nested_metric_plan(pid)
        self.require_wire(plan, nested_pid=pid)
        for wrong in ("missing", "misplaced", "other-pid", "threshold"):
            with self.subTest(wrong=wrong):
                invalid = deepcopy(plan)
                probes = invalid["cases"][0]["transitions"][0]["probes"]
                source = probes[0]["sources"][0]
                if wrong == "missing":
                    probes[0]["sources"] = []
                elif wrong == "misplaced":
                    probes[:] = [source["probe"]]
                elif wrong == "other-pid":
                    source["probe"]["pid"] += 1
                else:
                    invalid["metrics_thresholds"] = {"working_set_delta_mb": {"max": 16}}
                with self.assertRaisesRegex(ValueError, "nested metric plan"):
                    self.require_wire(invalid, nested_pid=pid)

    def test_implicit_threshold_requires_a_measured_original_delta(self):
        mib = 1024 ** 2
        cleanup = {"status": "PASS"}
        threshold = {"working_set_delta_mb": {"max": 16}}
        metrics = {"working_set_delta_mb": 32, "private_bytes_delta_mb": None, "partial": True,
                   "field_status": {"working_set_delta_mb": {"status": "PASS"},
                                    "private_bytes_delta_mb": {"status": "BLOCKED"}}}
        transition = {"status": "PASS", "metrics": metrics,
                      "actions": [{"route": "wait", "idle_ms": 2400}],
                      "probes": {"before": [{"kind": "file.json", "status": "PASS", "value": "nonce"}],
                                 "after": []}}
        reason = "metric threshold exceeded"
        violation = {"kind": "metric_threshold", "metric": "working_set_delta_mb", "value": 32,
                     "threshold": {"max": 16}}
        case = {"status": "FAIL", "reason": reason, "cleanup": cleanup,
                "transitions": [transition], "failed_assertions": [violation], "metrics": metrics}
        result = {"status": "FAIL", "reason": reason, "cleanup": cleanup, "action_count": 1,
                  "metrics_thresholds": threshold, "cases": [case]}
        record = {"nonce": "nonce", "plan": {"metrics_thresholds": threshold}, "reply": {"state": "running", "data": result},
                  "rssLowBytes": 40 * mib, "rssHighBytes": 72 * mib, "rssAfterBytes": 72 * mib}
        require_threshold_result(record)
        for wrong in (None, 12):
            with self.subTest(wrong=wrong):
                metrics["working_set_delta_mb"] = violation["value"] = wrong
                with self.assertRaisesRegex(ValueError, "RSS delta"):
                    require_threshold_result(record)

    def test_nested_witness_requires_positive_baseline_and_measured_stable_delta(self):
        def observation(value):
            source = {"id": "original-rss", "kind": "process.metric", "status": "PASS"}
            return {"kind": "oracle_pack", "status": "PASS", "evidence_ref": "diagnostic:oracle_pack:stopped-memory",
                    "value": {"id": "stopped-memory", "status": "PASS", "source_count": 1,
                              "sources": [{**source, "value": value}],
                              "manifest": {"sources": [{**source, "classification": "ORACLE_SOURCE_PASS"}]}}}

        before = observation({"working_set_mb": 42, "private_bytes_mb": None})
        after = observation({"working_set_delta_mb": 0, "private_bytes_delta_mb": None})
        transition = {"status": "PASS", "probes": {"before": [before], "after": [after]}}
        case = {"status": "PASS", "transitions": [transition], "cleanup": {"status": "PASS"}}
        result = {"status": "PASS", "action_count": 1, "cases": [case], "cleanup": {"status": "PASS"}}
        record = {"reply": {"state": "stopped", "data": result}, "rssBeforeBytes": 42 * 1024 ** 2, "rssAfterBytes": 42 * 1024 ** 2}
        require_nested_result(record)
        for phase, field, wrong in (("before", "working_set_mb", None), ("before", "working_set_mb", 0),
                                    ("before", "working_set_mb", 30), ("after", "working_set_delta_mb", 8),
                                    ("after", "working_set_delta_mb", None)):
            with self.subTest(phase=phase, field=field, wrong=wrong):
                invalid = deepcopy(record)
                invalid["reply"]["data"]["cases"][0]["transitions"][0]["probes"][phase][0]["value"]["sources"][0]["value"][field] = wrong
                with self.assertRaisesRegex(ValueError, "independent stopped RSS"):
                    require_nested_result(invalid)
        for source, field, wrong in ((before["value"]["sources"][0], "status", "BLOCKED"),
                                     (after["value"]["manifest"]["sources"][0], "classification", "ORACLE_SOURCE_BLOCKED")):
            with self.subTest(field=field, wrong=wrong):
                correct = source[field]
                source[field] = wrong
                with self.assertRaisesRegex(ValueError, "nested source"):
                    require_nested_result(record)
                source[field] = correct
