import unittest
from unittest.mock import patch

from tests.native_target_binding_consumer import ACTION, identify, require_runner


class BindingOracleTests(unittest.TestCase):
    def test_tree_must_match_each_fixture_identity_field(self):
        report = {"pid": 7, "processStartTicks": "100", "hwnd": "20"}
        tree = {"kind": "ui_window_tree", "process": {"processId": 7, "processIdentity": "process_7_start_100"},
                "window": {"hwnd": "20", "runtimeId": [1]},
                "nodes": [{"automationId": ACTION, "supportsInvoke": True, "runtimeId": [2]}]}
        self.assertEqual(identify(tree, report), {"processIdentity": "process_7_start_100", "hwnd": "20",
                                                 "rootRuntimeId": [1], "elementRuntimeId": [2]})
        for field, value in [("pid", 9), ("processStartTicks", "101"), ("hwnd", "30")]:
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "wrong process/window"):
                identify(tree, {**report, field: value})

    def test_self_hosted_runner_is_refused(self):
        with patch.dict("os.environ", {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "self-hosted",
                        "RUNNER_ARCH": "X64", "GITHUB_REPOSITORY": "thebtf/netcoredbg-mcp", "GITHUB_SHA": "abc"}):
            with self.assertRaisesRegex(ValueError, "isolated"):
                require_runner("abc")
