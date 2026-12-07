"""Data-only controls for the installed Linux startup discriminator."""

import unittest

from tests.native_linux_owned_memory import stock_configuration_outcome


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
