from pathlib import Path
import re
import unittest

from github_atomic_publish import generated_project_branch


WORKFLOW = (
    Path(__file__).resolve().parents[1]
    / ".github"
    / "workflows"
    / "generated-project-sandbox.yml"
)


class GeneratedProjectSandboxWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = WORKFLOW.read_text(encoding="utf-8")

    def test_workflow_is_manual_and_checkout_does_not_persist_credentials(self):
        self.assertIn("workflow_dispatch:", self.source)
        self.assertNotIn("\n  push:\n", self.source)
        self.assertIn("Publishing-capable sandbox runs are manual only.", self.source)
        self.assertIn("run-name: Grox sandbox ${{ inputs.project_branch || 'missing-branch' }} ${{ inputs.project_root || 'missing-root' }} ${{ inputs.project_commit_sha || 'synthetic' }}", self.source)
        self.assertIn("project_commit_sha:", self.source)
        self.assertIn('required: true\n        type: string', self.source)
        self.assertIn('PROJECT_COMMIT_SHA: ${{ inputs.project_commit_sha || \'\' }}', self.source)
        self.assertIn('[[ "$PROJECT_COMMIT_SHA" =~ ^[0-9a-f]{40}$ ]]', self.source)
        self.assertIn('actual_sha=$(git -C source rev-parse HEAD)', self.source)
        self.assertIn('[[ "$actual_sha" == "$PROJECT_COMMIT_SHA" ]]', self.source)
        self.assertIn("git ls-remote", self.source)
        self.assertIn('"refs/heads/$PROJECT_BRANCH"', self.source)
        verify_step = self.source.split("- name: Verify the exact generated project commit", 1)[1].split("- name: Prepare a clean build context", 1)[0]
        self.assertIn("PROJECT_BRANCH: ${{ inputs.project_branch }}", verify_step)
        self.assertIn('"refs/heads/$PROJECT_BRANCH"', verify_step)
        self.assertIn('[[ "$remote_branch_sha" == "$PROJECT_COMMIT_SHA" ]]', self.source)
        self.assertIn('ref: ${{ inputs.project_commit_sha || inputs.project_branch', self.source)
        self.assertIn("permissions:\n  contents: read", self.source)
        self.assertIn("persist-credentials: false", self.source)

    def test_registry_token_is_only_available_in_separate_publish_job(self):
        test_job = self.source.split("  publish-tested-image:", 1)[0]
        publish_job = self.source.split("  publish-tested-image:", 1)[1]
        self.assertIn("permissions:\n  contents: read", self.source)
        self.assertNotIn("packages: write", test_job)
        self.assertIn("packages: write", publish_job)
        self.assertIn("needs: isolated-smoke-test", publish_job)
        self.assertNotIn("secrets.GITHUB_TOKEN", test_job)
        self.assertIn("GHCR_TOKEN: ${{ secrets.GITHUB_TOKEN }}", publish_job)
        self.assertIn("docker login ghcr.io --username \"$GITHUB_ACTOR\" --password-stdin", publish_job)
        self.assertIn("docker save grox-generated-smoke", test_job)
        self.assertIn("docker load --input", publish_job)

    def test_manual_run_requires_and_verifies_exact_published_commit(self):
        dispatch = self.source.split("workflow_dispatch:", 1)[1].split("\npermissions:", 1)[0]
        self.assertIn("project_commit_sha:", dispatch)
        self.assertIn("required: true", dispatch)
        self.assertIn("Verify the exact generated project commit", self.source)
        self.assertIn("if: github.event_name == 'workflow_dispatch'", self.source)

    def test_push_fixture_fallback_does_not_claim_customer_commit_identity(self):
        self.assertIn("inputs.project_commit_sha || inputs.project_branch || 'generated-projects/order_0_b2c3d4'", self.source)
        self.assertIn('[[ -z "$PROJECT_COMMIT_SHA" ]]', self.source)

    def test_checkout_targets_grox_generated_projects_repository(self):
        self.assertIn(
            "repository: artemworkdesign20260-hue/grox-projects",
            self.source,
        )

    def test_project_branch_and_root_are_constrained(self):
        self.assertIn('[[ "$PROJECT_ROOT" =~ ^generated_projects/order_[0-9]+_[0-9a-f]{6}$ ]]', self.source)
        self.assertIn('expected_branch="generated-projects/${PROJECT_ROOT##*/}"', self.source)
        self.assertIn('[[ "$PROJECT_BRANCH" == "$expected_branch" ]]', self.source)
        self.assertIn('[[ "$PROJECT_ROOT" != *".."* ]]', self.source)

    def test_project_branch_matches_grox_generated_project_branch(self):
        root = "generated_projects/order_1036_5f93a8"
        self.assertEqual(
            generated_project_branch(root),
            "generated-projects/order_1036_5f93a8",
        )

    def test_project_root_matches_grox_publication_identity(self):
        pattern = r"generated_projects/order_[0-9]+_[0-9a-f]{6}"
        self.assertIsNotNone(re.fullmatch(pattern, "generated_projects/order_1036_5f93a8"))
        self.assertIsNone(re.fullmatch(pattern, "grox-projects/generated_projects/order_1036_5f93a8"))
        self.assertIsNone(re.fullmatch(pattern, "generated_projects/../secrets"))

    def test_build_context_rejects_symlinks_and_credential_files(self):
        self.assertIn('find "source/$PROJECT_ROOT" -type l', self.source)
        self.assertIn(r'find "source/$PROJECT_ROOT" -type f \(', self.source)
        self.assertNotIn(r'\\(', self.source)
        self.assertIn("-iname '.env'", self.source)
        self.assertIn("-iname '*.pem'", self.source)
        self.assertIn("-iname '*.key'", self.source)
        for credential_pattern in (
            "-iname '.env'",
            "-iname '*.p12'",
            "-iname '*.pfx'",
            "-iname '*.jks'",
            "-iname '*.keystore'",
            "-iname 'id_rsa'",
            "-iname 'id_ed25519'",
            "-iname 'credentials.json'",
            "-iname 'service-account*.json'",
            "-iname '.npmrc'",
            "-iname '.pypirc'",
            "-iname '*_credentials.*'",
            "-iname '*_secrets.*'",
        ):
            with self.subTest(pattern=credential_pattern):
                self.assertIn(credential_pattern, self.source)
        self.assertIn('rm -f "$RUNNER_TEMP/grox-project/.dockerignore"', self.source)

    def test_build_context_has_file_count_and_size_limits(self):
        self.assertIn('file_count=$(find "source/$PROJECT_ROOT" -type f | wc -l)', self.source)
        self.assertIn('total_bytes=$(du -sb "source/$PROJECT_ROOT" | cut -f1)', self.source)
        self.assertIn("file_count > 25 || total_bytes > 5242880", self.source)
        self.assertLess(
            self.source.index("Prepare a clean build context"),
            self.source.index("file_count=$(find"),
        )
        self.assertLess(
            self.source.index("file_count=$(find"),
            self.source.index("Reject unapproved or unpinned Python dependencies"),
        )

    def test_runtime_is_networkless_read_only_and_resource_bounded(self):
        for required in (
            "--network none",
            "--read-only",
            "--cap-drop ALL",
            "--security-opt no-new-privileges:true",
            "--pids-limit 64",
            "--memory 512m",
            "--cpus 1",
            "--tmpfs /tmp:rw,noexec,nosuid,nodev,size=64m",
            "--user 65532:65532",
            "timeout --signal=TERM --kill-after=10s 120s",
            'container_name="grox-generated-smoke-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"',
            "trap cleanup EXIT",
            'docker rm -f "$container_name"',
        ):
            with self.subTest(required=required):
                self.assertIn(required, self.source)

    def test_dependency_installation_uses_resolved_sha256_hashes(self):
        self.assertIn("--dry-run --ignore-installed --report /tmp/grox-pip-report.json", self.source)
        self.assertIn("report.get(\"install\")", self.source)
        self.assertIn('hashes.get("sha256")', self.source)
        self.assertIn('re.fullmatch(r"[0-9a-f]{64}", digest)', self.source)
        self.assertIn("--require-hashes -r /tmp/grox-requirements.lock", self.source)
        self.assertIn('".join(sorted(lines, key=str.lower)) + "\\n"', self.source)
        self.assertNotIn('"\\\\n".join(sorted(lines, key=str.lower))', self.source)
        self.assertIn("Resolved dependency is missing a safe exact version or SHA-256.", self.source)

    def test_sandbox_base_image_is_pinned_to_verified_multiarch_digest(self):
        self.assertIn(
            "FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14",
            self.source,
        )
        self.assertNotIn("FROM python:3.12-slim" + chr(10), self.source)
        self.assertIn("docker build --pull --platform linux/amd64", self.source)

    def test_hash_lock_dockerfile_uses_separate_valid_heredoc_instructions(self):
        dockerfile_start = self.source.index('cat > "$RUNNER_TEMP/Grox.Dockerfile"')
        dockerfile_end = self.source.index("\n          DOCKER", dockerfile_start)
        dockerfile = self.source[dockerfile_start:dockerfile_end]
        self.assertIn("# syntax=docker/dockerfile:1", dockerfile)
        self.assertIn("RUN python - <<'PY'", dockerfile)
        self.assertIn("RUN python -m pip install --no-cache-dir --only-binary=:all: --no-compile", dockerfile)
        self.assertNotIn("PY\n              && python -m pip install", dockerfile)

    def test_build_uses_wheels_only_for_untrusted_dependencies(self):
        self.assertIn(
            "RUN python -m pip install --no-cache-dir --only-binary=:all: --no-compile",
            self.source,
        )
        self.assertIn("--require-hashes -r /tmp/grox-requirements.lock", self.source)

    def test_dependencies_are_allowlisted_and_exactly_pinned_before_build(self):
        self.assertIn("Reject unapproved or unpinned Python dependencies", self.source)
        self.assertIn('unexpected = sorted(set(lines) - allowed)', self.source)
        self.assertIn('len(lines) != len(set(lines))', self.source)
        self.assertIn('"discord.py==2.7.1"', self.source)
        self.assertIn('"aiohttp==3.14.5"', self.source)
        self.assertLess(
            self.source.index("Reject unapproved or unpinned Python dependencies"),
            self.source.index("Build disposable test image"),
        )

    def test_successful_manual_run_publishes_digest_evidence_and_failure_diagnostics(self):
        self.assertIn("packages: write", self.source.split("  publish-tested-image:", 1)[1])
        self.assertIn("docker push", self.source.split("  publish-tested-image:", 1)[1])
        self.assertIn('push_output="$(docker push "$image_name:$PROJECT_COMMIT_SHA" 2>&1)"', self.source)
        self.assertIn("matches = re.findall(", self.source)
        self.assertNotIn("docker buildx imagetools inspect", self.source)
        self.assertIn("grox-image-evidence-${{ inputs.project_commit_sha }}", self.source.split("  publish-tested-image:", 1)[1])
        self.assertIn("grox-sandbox-diagnostics-${{ inputs.project_commit_sha }}-${{ github.run_attempt }}", self.source)
        self.assertIn("actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02", self.source)
        self.assertIn('"image_digest": digest', self.source)
        self.assertIn('"sandbox_conclusion": "success"', self.source)
        self.assertIn('"diagnostic_tail": tail', self.source)

    def test_self_test_receives_no_discord_or_database_secrets(self):
        self.assertIn('CMD ["python", "main.py"]', self.source)
        self.assertIn("grox-generated-smoke python main.py --self-test", self.source)
        self.assertIn("--env HOME=/tmp", self.source)
        self.assertNotIn("DISCORD_TOKEN", self.source)
        self.assertNotIn("DATABASE_URL", self.source)
        self.assertNotIn("GROQ_API_KEY", self.source)
        self.assertNotIn("GEMINI_API_KEY", self.source)


    def test_oversized_failure_diagnostics_omit_raw_tail(self):
        self.assertIn("truncated = len(raw) > limit", self.source)
        self.assertIn("Diagnostic output exceeded the safe capture limit; raw tail omitted.", self.source)
        self.assertIn("if truncated", self.source)

    def test_failure_diagnostics_redact_standalone_jwt_and_incomplete_private_keys(self):
        self.assertIn("PRIVATE KEY(?: BLOCK)?", self.source)
        self.assertIn("REDACTED_PRIVATE_KEY", self.source)
        self.assertIn("REDACTED_JWT", self.source)
        self.assertIn("Keep this in sync with sandbox_repair.sanitize_sandbox_diagnostic_tail.", self.source)

    def test_self_test_output_is_not_streamed_to_public_workflow_logs(self):
        self.assertIn(
            'grox-generated-smoke python main.py --self-test > "$RUNNER_TEMP/grox-self-test.log" 2>&1',
            self.source,
        )
        self.assertNotIn('| tee "$RUNNER_TEMP/grox-self-test.log"', self.source)
        self.assertNotIn("PIPESTATUS[0]", self.source)

    def test_failure_diagnostics_are_redacted_before_public_artifact_upload(self):
        diagnostic_step = self.source.split(
            "- name: Create bounded failure diagnostics", 1
        )[1].split("- name: Upload bounded failure diagnostics", 1)[0]
        for marker in (
            "import re",
            r"authorization\s*[:=]\s*bearer",
            r"authorization\s*[:=]\s*basic",
            r"authorization\s*[:=]\s*[A-Za-z][A-Za-z0-9_-]*",
            r"BEGIN [A-Z0-9 ]*PRIVATE KEY",
            "REDACTED_PRIVATE_KEY",
            "gsk_",
            "sk_(?:live|test)_",
            "rk_(?:live|test)_",
            "whsec_",
            "AIza",
            "rnd_",
            r"mfa\.",
            "AKIA",
            r"api[_-]?key",
            r"private[_-]?key",
            r"access[_-]?key",
            "A-Za-z0-9+.-]*://",
            "[REDACTED]",
        ):
            with self.subTest(marker=marker):
                self.assertIn(marker, diagnostic_step)
        self.assertLess(
            diagnostic_step.index("tail = re.sub"),
            diagnostic_step.index('"diagnostic_tail": tail'),
        )

    def test_pull_request_ci_checks_exact_embedded_dockerfile_with_buildkit(self):
        ci_workflow = (
            Path(__file__).resolve().parents[1]
            / ".github"
            / "workflows"
            / "generated-project-tests.yml"
        ).read_text(encoding="utf-8")
        self.assertIn("  dockerfile-frontend-check:", ci_workflow)
        self.assertIn("docker buildx build --check --file /tmp/Grox.Dockerfile", ci_workflow)
        self.assertIn('marker = "cat > " + chr(34) + "$RUNNER_TEMP/Grox.Dockerfile" + chr(34)', ci_workflow)
        self.assertIn("dockerfile = chr(10).join(line[10:] if line else \"\" for line in raw_lines)", ci_workflow)
        self.assertIn("docker build --pull --platform linux/amd64 --tag grox-sandbox-ci-smoke", ci_workflow)
        self.assertIn("grox-sandbox-ci-smoke python main.py --self-test", ci_workflow)
        self.assertIn("--network none", ci_workflow)
        self.assertIn("--read-only", ci_workflow)
        self.assertIn("--cap-drop ALL", ci_workflow)
        self.assertIn("--security-opt no-new-privileges:true", ci_workflow)
        self.assertIn("--pids-limit 64", ci_workflow)
        self.assertIn("--memory 512m", ci_workflow)
        self.assertIn("--user 65532:65532", ci_workflow)
        self.assertNotIn("packages: write", ci_workflow)
        self.assertIn("if: hashFiles('tests/fixtures/order_1049/main.py') != ''", ci_workflow)


if __name__ == "__main__":
    unittest.main()