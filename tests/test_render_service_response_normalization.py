import unittest

from render_deploy import normalize_render_service_response


class NormalizeRenderServiceResponseTests(unittest.TestCase):
    def test_accepts_valid_render_service_id(self):
        result = normalize_render_service_response(
            {
                "id": "srv-abc123",
                "name": "grox-order-2001-ab12cd",
                "url": "https://grox-order-2001-ab12cd.onrender.com",
            },
            "grox-order-2001-ab12cd",
        )
        self.assertEqual(result["id"], "srv-abc123")

    def test_rejects_missing_or_malformed_service_ids(self):
        invalid_ids = (None, "", " ", "ab", "../service", "srv/id", "srv id", True, 7)
        for service_id in invalid_ids:
            with self.subTest(service_id=service_id):
                with self.assertRaises(RuntimeError):
                    normalize_render_service_response(
                        {"id": service_id, "name": "grox-order-2001-ab12cd"},
                        "grox-order-2001-ab12cd",
                    )

    def test_rejects_service_name_mismatch(self):
        with self.assertRaises(RuntimeError):
            normalize_render_service_response(
                {"id": "srv-abc123", "name": "another-service"},
                "grox-order-2001-ab12cd",
            )


if __name__ == "__main__":
    unittest.main()
