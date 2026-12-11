import unittest

from env_config import parse_int_setting


class ParseIntSettingTests(unittest.TestCase):
    def test_parses_valid_integer_string_and_whitespace(self):
        self.assertEqual(parse_int_setting(" 42 ", 10, minimum=1, maximum=100), 42)

    def test_uses_default_for_missing_empty_and_whitespace_values(self):
        for value in (None, "", "   "):
            with self.subTest(value=value):
                self.assertEqual(parse_int_setting(value, 10, minimum=1, maximum=100), 10)

    def test_uses_default_for_malformed_values(self):
        for value in ("abc", "3.5", "1e3", "0x10", True, False, 3.5, [], {}):
            with self.subTest(value=value):
                self.assertEqual(parse_int_setting(value, 10, minimum=1, maximum=100), 10)

    def test_uses_default_for_values_outside_allowed_range(self):
        for value in ("0", "-1", "101"):
            with self.subTest(value=value):
                self.assertEqual(parse_int_setting(value, 10, minimum=1, maximum=100), 10)

    def test_accepts_exact_boundaries(self):
        self.assertEqual(parse_int_setting("1", 10, minimum=1, maximum=100), 1)
        self.assertEqual(parse_int_setting("100", 10, minimum=1, maximum=100), 100)

    def test_rejects_invalid_developer_bounds(self):
        for kwargs in (
            {"minimum": 5, "maximum": 1},
            {"minimum": 1, "maximum": 10},
        ):
            with self.subTest(kwargs=kwargs):
                default = 0 if kwargs["minimum"] == 1 and kwargs["maximum"] == 10 else 3
                with self.assertRaises(ValueError):
                    parse_int_setting("5", default, **kwargs)


if __name__ == "__main__":
    unittest.main()
