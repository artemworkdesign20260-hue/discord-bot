import unittest

from qa_diagnostics import safe_qa_url


class SafeQaUrlTests(unittest.TestCase):
    def test_removes_credentials_path_query_and_fragment(self):
        self.assertEqual(
            safe_qa_url("https://user:pass@example.com/private/token?api_key=secret#fragment"),
            "https://example.com",
        )

    def test_preserves_explicit_port(self):
        self.assertEqual(safe_qa_url("http://localhost:8080/a?token=x"), "http://localhost:8080")

    def test_handles_ipv6_host(self):
        self.assertEqual(safe_qa_url("http://[::1]:8080/path"), "http://[::1]:8080")

    def test_rejects_non_http_urls_and_invalid_values(self):
        for value in ("file:///etc/passwd", "javascript:alert(1)", "", None, "https://"):
            with self.subTest(value=value):
                self.assertEqual(safe_qa_url(value), "[URL приховано]")


if __name__ == "__main__":
    unittest.main()
