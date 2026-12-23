from pathlib import Path
import unittest


WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "generated-project-sandbox.yml"


class GeneratedProjectSandboxBootstrapWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = WORKFLOW.read_text(encoding="utf-8")

    def test_push_bootstrap_is_limited_to_main_and_workflow_file(self):
        trigger = self.source.split("\non:", 1)[1].split("\npermissions:", 1)[0]
        self.assertIn("\n  push:\n", trigger)
        self.assertIn("\n    branches:\n      - main\n", trigger)
        self.assertIn(
            '\n    paths:\n      - ".github/workflows/generated-project-sandbox.yml"\n',
            trigger,
        )
        self.assertNotIn("\n  pull_request:", trigger)

    def test_customer_project_runs_are_manual_and_require_exact_identity(self):
        dispatch = self.source.split("\n  workflow_dispatch:", 1)[1].split("\npermissions:", 1)[0]
        for field in ("project_branch:", "project_root:", "project_commit_sha:"):
            self.assertIn(field, dispatch)
        self.assertEqual(dispatch.count("required: true"), 3)
        self.assertIn('if: github.event_name == \'workflow_dispatch\'', self.source)
        self.assertIn("Verify the exact generated project commit", self.source)
        self.assertIn('[[ "$actual_sha" == "$PROJECT_COMMIT_SHA" ]]', self.source)
        self.assertIn('[[ "$remote_branch_sha" == "$PROJECT_COMMIT_SHA" ]]', self.source)

    def test_push_event_uses_only_the_non_customer_synthetic_fixture(self):
        self.assertIn("generated-projects/order_0_b2c3d4", self.source)
        self.assertIn("generated_projects/order_0_b2c3d4", self.source)
        self.assertIn("PROJECT_COMMIT_SHA: ${{ inputs.project_commit_sha || '' }}", self.source)
        self.assertIn('if [[ "$EVENT_NAME" == "workflow_dispatch" ]]; then', self.source)
        self.assertIn('[[ -z "$PROJECT_COMMIT_SHA" ]]', self.source)

    def test_image_publication_and_evidence_are_manual_dispatch_only(self):
        for step in (
            "Publish tested image to GitHub Container Registry",
            "Upload immutable image evidence",
            "Create bounded failure diagnostics",
            "Upload bounded failure diagnostics",
        ):
            marker = f"- name: {step}"
            self.assertIn(marker, self.source)
            section = self.source.split(marker, 1)[1].split("\n      - name:", 1)[0]
            self.assertIn("if: ", section)
            self.assertIn("github.event_name == 'workflow_dispatch'", section)

    def test_generated_code_runs_without_secrets_or_network(self):
        self.assertIn("persist-credentials: false", self.source)
        self.assertIn("--network none", self.source)
        self.assertIn("--read-only", self.source)
        self.assertIn("--cap-drop ALL", self.source)
        self.assertIn("--security-opt no-new-privileges:true", self.source)
        self.assertIn("--pids-limit 64", self.source)
        self.assertIn("--memory 512m", self.source)
        self.assertIn("--cpus 1", self.source)
        self.assertIn("python main.py --self-test", self.source)
        self.assertNotIn("DISCORD_TOKEN", self.source)
        self.assertNotIn("DATABASE_URL", self.source)


if __name__ == "__main__":
    unittest.main()
