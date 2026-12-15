import unittest

from dual_brain import parse_review_response


class DualBrainReviewTests(unittest.TestCase):
    def test_parses_plain_json_approval(self):
        result = parse_review_response('{"approved": true, "issues": []}')
        self.assertEqual(result, {"approved": True, "issues": []})

    def test_parses_fenced_json_with_review_issues(self):
        result = parse_review_response(
            '```json\n{"approved": false, "issues": ["Missing token check"]}\n```'
        )
        self.assertFalse(result["approved"])
        self.assertEqual(result["issues"], ["Missing token check"])

    def test_rejects_non_json_review(self):
        with self.assertRaises(ValueError):
            parse_review_response("Looks good to me.")

    def test_rejects_missing_approval_flag(self):
        with self.assertRaises(ValueError):
            parse_review_response('{"issues": []}')


    def test_rejects_approved_review_with_unresolved_issues(self):
        with self.assertRaises(ValueError):
            parse_review_response(
                '{"approved": true, "issues": ["Still broken"]}'
            )


if __name__ == "__main__":
    unittest.main()