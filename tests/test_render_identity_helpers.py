import ast
from pathlib import Path
import unittest


def load_helpers():
    source = (Path(__file__).resolve().parents[1] / "render_deploy.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    names = {"select_render_service_candidate", "render_service_matches_request", "render_service_url_matches_name"}
    nodes = [
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in names
    ]
    namespace = {"re": __import__("re"), "urlsplit": __import__("urllib.parse", fromlist=["urlsplit"]).urlsplit}
    exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])),
                 str(Path(__file__).resolve().parents[1] / "render_deploy.py"), "exec"), namespace)
    return namespace


class RenderIdentityHelperTests(unittest.TestCase):
    def setUp(self):
        self.helpers = load_helpers()
        self.expected = {
            "service_name": "grox-order-2001-ab12cd",
            "owner_id": "owner_123",
            "repo": "owner/projects",
            "branch": "generated-projects/order_2001_ab12cd",
            "root_dir": "generated_projects/order_2001_ab12cd",
        }
        self.service = {
            "id": "srv_exact",
            "name": self.expected["service_name"],
            "ownerId": self.expected["owner_id"],
            "type": "web_service",
            "repo": "https://github.com/owner/projects.git",
            "branch": self.expected["branch"],
            "rootDir": self.expected["root_dir"],
        }

    def test_exact_identity_is_accepted(self):
        self.assertTrue(self.helpers["render_service_matches_request"](
            self.service, **self.expected
        ))

    def test_each_identity_field_mismatch_is_rejected(self):
        for field, wrong in (
            ("name", "other-service"),
            ("ownerId", "owner_other"),
            ("type", "private_service"),
            ("repo", "https://github.com/owner/other.git"),
            ("branch", "other-branch"),
            ("rootDir", "generated_projects/other"),
            ("id", ""),
        ):
            with self.subTest(field=field):
                candidate = dict(self.service)
                candidate[field] = wrong
                self.assertFalse(self.helpers["render_service_matches_request"](
                    candidate, **self.expected
                ))

    def test_repository_url_normalization_accepts_git_suffix_and_trailing_slash(self):
        candidate = dict(self.service)
        candidate["repo"] = "https://github.com/owner/projects.git/"
        self.assertTrue(self.helpers["render_service_matches_request"](
            candidate, **self.expected
        ))

    def test_service_url_must_match_exact_canonical_render_hostname(self):
        matches = self.helpers["render_service_url_matches_name"]
        expected = self.expected["service_name"]
        self.assertTrue(matches(
            "https://grox-order-2001-ab12cd.onrender.com", expected
        ))
        self.assertTrue(matches(
            "https://grox-order-2001-ab12cd.onrender.com/", expected
        ))
        for url in (
            "https://attacker.example",
            "https://grox-order-2001-ab12cd.onrender.com.attacker.example",
            "https://grox-order-2001-ab12cd.onrender.com@attacker.example",
            "http://grox-order-2001-ab12cd.onrender.com",
            "https://grox-order-2001-ab12cd.onrender.com:444",
            "https://grox-order-2001-ab12cd.onrender.com/health",
            "https://grox-order-2001-ab12cd.onrender.com/?next=attacker",
        ):
            with self.subTest(url=url):
                self.assertFalse(matches(url, expected))

    def test_candidate_selector_requires_one_exact_name(self):
        selector = self.helpers["select_render_service_candidate"]
        exact = dict(self.service)
        self.assertEqual(selector([{"service": exact}], self.expected["service_name"]), exact)
        self.assertIsNone(selector([{"name": "unrelated"}], self.expected["service_name"]))
        with self.assertRaises(RuntimeError):
            selector([
                dict(self.service, id="srv_one"),
                dict(self.service, id="srv_two"),
            ], self.expected["service_name"])

    def test_candidate_selector_rejects_malformed_list(self):
        with self.assertRaises(RuntimeError):
            self.helpers["select_render_service_candidate"](
                {"items": []}, self.expected["service_name"]
            )


if __name__ == "__main__":
    unittest.main()
