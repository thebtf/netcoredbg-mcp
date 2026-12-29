import unittest

from .native_clean_windows_product import require_source_cancellation


class SourceCancellationTests(unittest.TestCase):
    def setUp(self):
        self.prefix = [{"method": name} for name in ("initialize", "notifications/initialized", "tools/list")]
        self.held = {"method": "tools/call", "id": "held-source"}
        self.recovery = {"method": "tools/call", "id": 2}
        self.cancel = {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": "held-source"}}

    def check(self, *frames):
        require_source_cancellation([*self.prefix, self.held, *frames], self.held, self.recovery)

    def test_explicit_cancellation_with_or_without_sdk_pair(self):
        self.check(self.cancel, self.recovery)
        self.check(self.cancel, self.cancel.copy(), self.recovery)

    def test_late_identical_second_notification(self):
        with self.assertRaises(RuntimeError):
            self.check(self.cancel, self.recovery, self.cancel.copy())

    def test_foreign_or_changed_second_notification(self):
        for change in ({"params": {"requestId": 2}}, {"id": 3}, {"method": "ping"},
                       {"params": {"requestId": "held-source", "reason": "changed"}}):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                self.check(self.cancel, self.cancel | change, self.recovery)

    def test_triple_cancellation(self):
        with self.assertRaises(RuntimeError):
            self.check(self.cancel, self.cancel.copy(), self.cancel.copy(), self.recovery)

    def test_missing_cancellation(self):
        with self.assertRaises(RuntimeError):
            self.check(self.recovery)
