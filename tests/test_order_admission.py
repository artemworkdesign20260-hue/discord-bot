import unittest

from order_admission import maintenance_mode_blocks_orders


class MaintenanceModeBlocksOrdersTests(unittest.TestCase):
    def test_unset_setting_preserves_legacy_admission(self):
        self.assertFalse(maintenance_mode_blocks_orders(None))

    def test_truthy_values_block_new_orders(self):
        for value in ("1", "true", " TRUE ", "yes", "on", "enabled"):
            with self.subTest(value=value):
                self.assertTrue(maintenance_mode_blocks_orders(value))

    def test_false_values_keep_admission_open(self):
        for value in ("0", "false", " FALSE ", "no", "off", "disabled"):
            with self.subTest(value=value):
                self.assertFalse(maintenance_mode_blocks_orders(value))

    def test_empty_or_malformed_values_fail_closed(self):
        for value in ("", " ", "treu", "maintenance", "2"):
            with self.subTest(value=value):
                self.assertTrue(maintenance_mode_blocks_orders(value))


if __name__ == "__main__":
    unittest.main()
