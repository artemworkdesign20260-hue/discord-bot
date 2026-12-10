from pathlib import Path
import unittest


class RepositorySecurityHygieneTests(unittest.TestCase):
    def test_gitignore_excludes_local_secrets_and_python_artifacts(self):
        root = Path(__file__).resolve().parents[1]
        gitignore = (root / ".gitignore").read_text(encoding="utf-8")
        for entry in (".env", ".env.*", "*.pem", "*.key", "__pycache__/", ".venv/"):
            with self.subTest(entry=entry):
                self.assertIn(entry, gitignore)

    def test_gitignore_keeps_an_environment_template_trackable(self):
        root = Path(__file__).resolve().parents[1]
        gitignore = (root / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("!.env.example", gitignore)


if __name__ == "__main__":
    unittest.main()
