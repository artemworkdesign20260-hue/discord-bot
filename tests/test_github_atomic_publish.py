import unittest

from github_atomic_publish import build_github_tree_entries


class GitHubAtomicPublishTests(unittest.TestCase):
    def test_builds_all_files_under_project_root(self):
        entries = build_github_tree_entries(
            "generated_projects/order_1001_ab12cd",
            {"main.py": "print('ok')", "requirements.txt": "discord.py\n"},
        )
        self.assertEqual(len(entries), 2)
        self.assertEqual(
            [entry["path"] for entry in entries],
            [
                "generated_projects/order_1001_ab12cd/main.py",
                "generated_projects/order_1001_ab12cd/requirements.txt",
            ],
        )
        self.assertTrue(all(entry["type"] == "blob" for entry in entries))

    def test_rejects_empty_file_set(self):
        with self.assertRaises(ValueError):
            build_github_tree_entries("generated_projects/order_1_x", {})

    def test_rejects_parent_directory_traversal(self):
        with self.assertRaises(ValueError):
            build_github_tree_entries("generated_projects/order_1_x", {"../main.py": "bad"})

    def test_rejects_absolute_file_path(self):
        with self.assertRaises(ValueError):
            build_github_tree_entries("generated_projects/order_1_x", {"/tmp/main.py": "bad"})

    def test_rejects_windows_path_separator(self):
        with self.assertRaises(ValueError):
            build_github_tree_entries("generated_projects/order_1_x", {"sub\\main.py": "bad"})

    def test_rejects_non_text_content(self):
        with self.assertRaises(ValueError):
            build_github_tree_entries("generated_projects/order_1_x", {"main.py": b"bytes"})

    def test_rejects_invalid_project_root(self):
        with self.assertRaises(ValueError):
            build_github_tree_entries("../outside", {"main.py": "bad"})


if __name__ == "__main__":
    unittest.main()
