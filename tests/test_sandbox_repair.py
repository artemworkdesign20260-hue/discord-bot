import unittest
from types import SimpleNamespace

from sandbox_repair import (
    MAX_SANDBOX_REPAIR_ATTEMPTS,
    normalize_sandbox_repair_files,
    build_sandbox_repair_context,
    sanitize_sandbox_diagnostic_tail,
    sandbox_repair_fingerprint,
    sandbox_repair_publish_fingerprint,
    sandbox_repair_operation_key,
    serialize_sandbox_repair_files,
    deserialize_sandbox_repair_files,
    restore_sandbox_repair_payload,
    prepare_sandbox_repair_payload,
    prepare_sandbox_repair_order_state,
    sandbox_repair_diagnostic_fingerprint,
    validate_sandbox_repair_order_state,
)


class SandboxRepairPrimitiveTests(unittest.TestCase):
    def setUp(self):
        self.files = {"main.py": "print('fixed')\n", "requirements.txt": "discord.py\n"}

    def test_normalizes_only_exact_bounded_file_pair(self):
        self.assertEqual(normalize_sandbox_repair_files(self.files), self.files)

    def test_rejects_unexpected_or_missing_files(self):
        for files in (
            {"main.py": "print('x')"},
            {**self.files, "README.md": "extra"},
        ):
            with self.subTest(files=files), self.assertRaises(ValueError):
                normalize_sandbox_repair_files(files)

    def test_rejects_empty_oversized_and_nul_content(self):
        invalid = (
            {"main.py": "", "requirements.txt": "discord.py"},
            {"main.py": "x" * 48_001, "requirements.txt": "discord.py"},
            {"main.py": "print('x')\x00", "requirements.txt": "discord.py"},
        )
        for files in invalid:
            with self.subTest(files=files), self.assertRaises(ValueError):
                normalize_sandbox_repair_files(files)

    def test_operation_key_is_stable_and_attempt_specific(self):
        root = "generated_projects/order_42_abcdef"
        branch = "generated-projects/order_42_abcdef"
        first = sandbox_repair_operation_key(root, branch, 1)
        second = sandbox_repair_operation_key(root, branch, 2)
        self.assertNotEqual(first, second)
        self.assertEqual(first, sandbox_repair_operation_key(root, branch, 1))
        self.assertIn(":repair:1", first)

    def test_rejects_attempt_outside_bounded_budget(self):
        with self.assertRaises(ValueError):
            sandbox_repair_operation_key(
                "generated_projects/order_42_abcdef",
                "generated-projects/order_42_abcdef",
                MAX_SANDBOX_REPAIR_ATTEMPTS + 1,
            )
        with self.assertRaises(ValueError):
            sandbox_repair_operation_key(
                "generated_projects/order_42_abcdef",
                "generated-projects/order_42_abcdef",
                True,
            )

    def test_fingerprint_binds_attempt_source_and_exact_files(self):
        common = dict(
            repository="owner/projects",
            branch="generated-projects/order_42_abcdef",
            root_dir="generated_projects/order_42_abcdef",
            source_commit_sha="a" * 40,
            files=self.files,
        )
        first, normalized = sandbox_repair_fingerprint(attempt=1, **common)
        same, _ = sandbox_repair_fingerprint(attempt=1, **common)
        next_attempt, _ = sandbox_repair_fingerprint(attempt=2, **common)
        changed_source, _ = sandbox_repair_fingerprint(
            attempt=1, **{**common, "source_commit_sha": "b" * 40}
        )
        changed_files, _ = sandbox_repair_fingerprint(
            attempt=1, **{**common, "files": {**self.files, "main.py": "print('other')"}}
        )
        self.assertEqual(first, same)
        self.assertEqual(set(normalized), {"main.py", "requirements.txt"})
        self.assertEqual(len({first, next_attempt, changed_source, changed_files}), 4)


    def test_rejects_unsafe_branch_and_repository_names(self):
        common = dict(
            root_dir="generated_projects/order_42_abcdef",
            attempt=1,
        )
        for invalid_branch in ("bad branch", "bad..branch", "release.", "release.lock", "bad//branch"):
            with self.subTest(branch=invalid_branch), self.assertRaises(ValueError):
                sandbox_repair_operation_key(
                    branch=invalid_branch,
                    **common,
                )
        for invalid_repository in ("owner", "../repo", ".owner/repo", "owner/.repo", "owner/repo.", "owner/repo/extra"):
            with self.subTest(repository=invalid_repository), self.assertRaises(ValueError):
                sandbox_repair_fingerprint(
                    repository=invalid_repository,
                    branch="generated-projects/order_42_abcdef",
                    root_dir=common["root_dir"],
                    attempt=1,
                    source_commit_sha="a" * 40,
                    files=self.files,
                )


    def test_durable_snapshot_round_trips_exact_files_canonically(self):
        snapshot = serialize_sandbox_repair_files(self.files)
        self.assertEqual(deserialize_sandbox_repair_files(snapshot), self.files)
        self.assertEqual(snapshot, serialize_sandbox_repair_files(dict(reversed(list(self.files.items())))))

    def test_durable_snapshot_rejects_corruption_and_unsupported_schema(self):
        invalid = (
            "",
            "{",
            '{"schema_version":2,"files":{"main.py":"x","requirements.txt":"y"}}',
            '{"schema_version":true,"files":{"main.py":"x","requirements.txt":"y"}}',
            '{"schema_version":1,"files":{"main.py":"x","requirements.txt":"y","extra.py":"z"}}',
            '{"schema_version":1,"files":{"main.py":"x","main.py":"y","requirements.txt":"z"}}',
        )
        for snapshot in invalid:
            with self.subTest(snapshot=snapshot), self.assertRaises(ValueError):
                deserialize_sandbox_repair_files(snapshot)

    def test_durable_snapshot_rejects_oversized_storage_payload(self):
        with self.assertRaises(ValueError):
            deserialize_sandbox_repair_files(" " * 53_257)

    def test_rejects_malformed_source_sha(self):
        with self.assertRaises(ValueError):
            sandbox_repair_fingerprint(
                repository="owner/projects",
                branch="generated-projects/order_42_abcdef",
                root_dir="generated_projects/order_42_abcdef",
                attempt=1,
                source_commit_sha="not-a-sha",
                files=self.files,
            )

    def test_sanitizes_diagnostic_tail_before_persistence(self):
        discord_token = "A" * 24 + "." + "B" * 6 + "." + "C" * 27
        mfa_token = "mfa." + "D" * 84
        slack_token = "xoxb-" + "E" * 30
        groq_key = "gsk_" + "G" * 40
        gemini_key = "AIza" + "H" * 35
        render_key = "rnd_" + "I" * 35
        aws_key = "AKIA" + "F" * 16
        stripe_secret = "sk_live_" + "J" * 32
        stripe_restricted = "rk_test_" + "K" * 32
        stripe_webhook = "whsec_" + "L" * 32
        raw = " ".join((
            "Authorization: Bearer bearersecret",
            "Authorization: Token authschemesecret",
            "token=plainsecret",
            "https://user:pass@example.com",
            "postgresql://dbuser:dbpassword@db.example:5432/grox",
            "redis://cacheuser:cachepassword@cache.example:6379/0",
            "PRIVATE_KEY=inline-private-material",
            "AWS_SECRET_ACCESS_KEY=inline-aws-secret",
            discord_token,
            mfa_token,
            slack_token,
            groq_key,
            gemini_key,
            render_key,
            aws_key, stripe_secret, stripe_restricted, stripe_webhook,
        ))
        safe = sanitize_sandbox_diagnostic_tail(raw)
        for secret in (
            "bearersecret", "authschemesecret", "plainsecret", "user:pass",
            "dbuser:dbpassword", "cacheuser:cachepassword",
            "inline-private-material", "inline-aws-secret",
            discord_token, mfa_token, slack_token, groq_key, gemini_key, render_key, aws_key,
            stripe_secret, stripe_restricted, stripe_webhook,
        ):
            self.assertNotIn(secret, safe)
        self.assertIn("[REDACTED_DISCORD_TOKEN]", safe)
        self.assertIn("[REDACTED_AWS_KEY]", safe)

    def test_sanitizes_basic_auth_and_pem_private_keys(self):
        private_key = (
            "-----BEGIN OPENSSH PRIVATE KEY-----\n"
            "super-secret-private-key-material\n"
            "-----END OPENSSH PRIVATE KEY-----"
        )
        raw = (
            "Authorization: Basic dXNlcjpzdXBlcnNlY3JldA==\n"
            + private_key
        )
        safe = sanitize_sandbox_diagnostic_tail(raw)
        self.assertNotIn("dXNlcjpzdXBlcnNlY3JldA==", safe)
        self.assertNotIn("super-secret-private-key-material", safe)
        self.assertIn("[REDACTED_PRIVATE_KEY]", safe)
        self.assertIn("Authorization: Basic [REDACTED]", safe)

    def test_sanitizes_standalone_jwt_and_unterminated_private_key_block(self):
        jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyIn0.signaturematerial123456"
        unfinished_key = (
            "-----BEGIN PGP PRIVATE KEY BLOCK-----\n"
            "private-key-material-that-must-not-leak"
        )
        safe = sanitize_sandbox_diagnostic_tail("token follows: " + jwt + "\n" + unfinished_key)
        self.assertNotIn(jwt, safe)
        self.assertNotIn("private-key-material-that-must-not-leak", safe)
        self.assertIn("[REDACTED_JWT]", safe)
        self.assertIn("[REDACTED_PRIVATE_KEY]", safe)

    def test_diagnostic_tail_sanitizer_rejects_oversized_or_control_data(self):
        for raw in ("x" * 65_537, "bad\x00log"):
            with self.subTest(raw_length=len(raw)), self.assertRaises(ValueError):
                sanitize_sandbox_diagnostic_tail(raw)

    def test_builds_repair_context_only_from_exact_untruncated_diagnostics(self):
        sha = "a" * 40
        diagnostic = {
            "artifact_id": 17,
            "source_commit_sha": sha,
            "workflow_run_id": 23,
            "run_attempt": 2,
            "exit_code": 1,
            "truncated": False,
            "diagnostic_tail": "RuntimeError: missing dependency\\n",
        }
        context = build_sandbox_repair_context(
            source_commit_sha=sha, files=self.files, diagnostic=diagnostic
        )
        self.assertEqual(context["commit_sha"], sha)
        self.assertEqual(context["files"], self.files)
        self.assertEqual(context["diagnostic"]["workflow_run_id"], 23)

    def test_repair_context_redacts_credentials_from_untrusted_logs(self):
        sha = "a" * 40
        diagnostic = {
            "artifact_id": 17, "source_commit_sha": sha,
            "workflow_run_id": 23, "run_attempt": 1, "exit_code": 1,
            "truncated": False,
            "diagnostic_tail": "Authorization: Bearer abcdefghijklmnop token=supersecret https://user:pass@example.com",
        }
        context = build_sandbox_repair_context(
            source_commit_sha=sha, files=self.files, diagnostic=diagnostic
        )
        tail = context["diagnostic"]["diagnostic_tail"]
        self.assertNotIn("abcdefghijklmnop", tail)
        self.assertNotIn("supersecret", tail)
        self.assertNotIn("user:pass", tail)

    def test_repair_context_redacts_discord_slack_and_aws_tokens(self):
        sha = "a" * 40
        discord_token = "A" * 24 + "." + "B" * 6 + "." + "C" * 27
        mfa_token = "mfa." + "D" * 84
        slack_token = "xoxb-" + "E" * 30
        aws_key = "AKIA" + "F" * 16
        diagnostic = {
            "artifact_id": 17, "source_commit_sha": sha,
            "workflow_run_id": 23, "run_attempt": 1, "exit_code": 1,
            "truncated": False,
            "diagnostic_tail": " ".join((discord_token, mfa_token, slack_token, aws_key)),
        }
        context = build_sandbox_repair_context(
            source_commit_sha=sha, files=self.files, diagnostic=diagnostic
        )
        tail = context["diagnostic"]["diagnostic_tail"]
        for secret in (discord_token, mfa_token, slack_token, aws_key):
            self.assertNotIn(secret, tail)
        self.assertIn("[REDACTED_DISCORD_TOKEN]", tail)
        self.assertIn("[REDACTED_AWS_KEY]", tail)


    def test_repair_context_rejects_mismatched_truncated_or_oversized_evidence(self):
        sha = "a" * 40
        base = {
            "artifact_id": 17, "source_commit_sha": sha,
            "workflow_run_id": 23, "run_attempt": 1, "exit_code": 1,
            "truncated": False, "diagnostic_tail": "failed",
        }
        invalid = (
            {**base, "source_commit_sha": "b" * 40},
            {**base, "truncated": True},
            {**base, "diagnostic_tail": "x" * 8_001},
            {**base, "exit_code": 0},
            {**base, "artifact_id": True},
            {**base, "workflow_run_id": 0},
            {**base, "workflow_run_id": True},
            {**base, "run_attempt": 0},
            {**base, "run_attempt": True},
            {**base, "exit_code": True},
            {**base, "diagnostic_tail": "   "},
            {**base, "diagnostic_tail": "bad\x00log"},
        )
        for diagnostic in invalid:
            with self.subTest(diagnostic=diagnostic), self.assertRaises(ValueError):
                build_sandbox_repair_context(
                    source_commit_sha=sha, files=self.files, diagnostic=diagnostic
                )



    def test_prepares_order_repair_snapshot_only_from_matching_failed_sandbox_evidence(self):
        source_sha = "a" * 40
        order = SimpleNamespace(
            order_id=42,
            project_commit_sha=source_sha,
            project_branch="generated-projects/order_42_abcdef",
            project_repo_path="generated_projects/order_42_abcdef",
            sandbox_repair_attempt=0,
            sandbox_repair_operation_key=None,
            sandbox_repair_files_json=None,
            sandbox_repair_source_commit_sha=None,
            sandbox_repair_request_fingerprint=None,
            sandbox_repair_commit_sha=None,
            sandbox_repair_output_files_json=None,
            sandbox_repair_publish_fingerprint=None,
        )
        diagnostic = {
            "artifact_id": 17,
            "source_commit_sha": source_sha,
            "workflow_run_id": 23,
            "run_attempt": 1,
            "exit_code": 1,
            "truncated": False,
            "diagnostic_tail": "RuntimeError: missing dependency\\n",
        }

        payload = prepare_sandbox_repair_order_state(
            order,
            repository="owner/projects",
            branch=order.project_branch,
            root_dir=order.project_repo_path,
            source_commit_sha=source_sha,
            files=self.files,
            diagnostic=diagnostic,
        )

        restored = validate_sandbox_repair_order_state(
            order, repository="owner/projects"
        )
        self.assertEqual(payload["attempt"], 1)
        self.assertEqual(restored["phase"], "prepared")
        self.assertEqual(restored["files"], self.files)
        self.assertEqual(restored["diagnostic"]["source_commit_sha"], source_sha)
        self.assertEqual(order.sandbox_diagnostic_workflow_run_id, 23)
        self.assertEqual(order.sandbox_repair_operation_key, payload["operation_key"])

    def test_identical_sandbox_failure_is_blocked_but_distinct_failure_can_retry(self):
        first_sha = "a" * 40
        second_sha = "b" * 40
        order = SimpleNamespace(
            order_id=42, project_commit_sha=first_sha,
            project_branch="generated-projects/order_42_abcdef",
            project_repo_path="generated_projects/order_42_abcdef",
            sandbox_repair_attempt=0, sandbox_repair_operation_key=None,
            sandbox_repair_files_json=None, sandbox_repair_source_commit_sha=None,
            sandbox_repair_request_fingerprint=None, sandbox_repair_commit_sha=None,
            sandbox_repair_output_files_json=None, sandbox_repair_publish_fingerprint=None,
            sandbox_repair_diagnostic_fingerprint=None,
        )
        first_diagnostic = {
            "artifact_id": 17, "source_commit_sha": first_sha,
            "workflow_run_id": 23, "run_attempt": 1, "exit_code": 1,
            "truncated": False, "diagnostic_tail": "ModuleNotFoundError: discord\n",
        }
        prepare_sandbox_repair_order_state(
            order, repository="owner/projects", branch=order.project_branch,
            root_dir=order.project_repo_path, source_commit_sha=first_sha,
            files=self.files, diagnostic=first_diagnostic,
        )
        expected_fingerprint = sandbox_repair_diagnostic_fingerprint(first_diagnostic)
        self.assertEqual(order.sandbox_repair_diagnostic_fingerprint, expected_fingerprint)
        validate_sandbox_repair_order_state(order, repository="owner/projects")

        # Missing durable fingerprints must not silently disable repeat detection.
        legacy_order = SimpleNamespace(**vars(order))
        legacy_order.sandbox_repair_diagnostic_fingerprint = None
        with self.assertRaisesRegex(ValueError, "fingerprint is missing or invalid"):
            validate_sandbox_repair_order_state(legacy_order, repository="owner/projects")

        # Run IDs, artifact IDs, and source SHA change after repair; the same
        # exact failure payload must still be recognized as a repeat.
        repeated = {
            **first_diagnostic, "artifact_id": 18, "source_commit_sha": second_sha,
            "workflow_run_id": 24, "run_attempt": 1,
        }
        order.project_commit_sha = second_sha
        with self.assertRaisesRegex(ValueError, "exact same diagnostic repeated"):
            prepare_sandbox_repair_order_state(
                order, repository="owner/projects", branch=order.project_branch,
                root_dir=order.project_repo_path, source_commit_sha=second_sha,
                files=self.files, diagnostic=repeated,
            )
        self.assertEqual(order.sandbox_repair_attempt, 1)
        self.assertEqual(order.sandbox_repair_diagnostic_fingerprint, expected_fingerprint)

        # A genuinely different diagnostic is eligible for the second bounded attempt.
        distinct = {**repeated, "diagnostic_tail": "ImportError: another dependency\n"}
        payload = prepare_sandbox_repair_order_state(
            order, repository="owner/projects", branch=order.project_branch,
            root_dir=order.project_repo_path, source_commit_sha=second_sha,
            files=self.files, diagnostic=distinct,
        )
        self.assertEqual(payload["attempt"], 2)
        self.assertNotEqual(order.sandbox_repair_diagnostic_fingerprint, expected_fingerprint)
        validate_sandbox_repair_order_state(order, repository="owner/projects")
    def test_repair_snapshot_preparation_rejects_mismatched_sha_without_mutating_order(self):
        source_sha = "a" * 40
        order = SimpleNamespace(
            project_commit_sha="b" * 40,
            sandbox_repair_attempt=0,
            sandbox_repair_operation_key=None,
            sandbox_repair_files_json=None,
            sandbox_repair_source_commit_sha=None,
            sandbox_repair_request_fingerprint=None,
            sandbox_repair_commit_sha=None,
            sandbox_repair_output_files_json=None,
            sandbox_repair_publish_fingerprint=None,
        )
        diagnostic = {
            "artifact_id": 17,
            "source_commit_sha": source_sha,
            "workflow_run_id": 23,
            "run_attempt": 1,
            "exit_code": 1,
            "truncated": False,
            "diagnostic_tail": "failed",
        }

        with self.assertRaisesRegex(ValueError, "does not match"):
            prepare_sandbox_repair_order_state(
                order,
                repository="owner/projects",
                branch="generated-projects/order_42_abcdef",
                root_dir="generated_projects/order_42_abcdef",
                source_commit_sha=source_sha,
                files=self.files,
                diagnostic=diagnostic,
            )

        self.assertEqual(order.sandbox_repair_attempt, 0)
        self.assertIsNone(order.sandbox_repair_operation_key)
        self.assertIsNone(order.sandbox_repair_files_json)

    def test_restart_restores_exact_repair_payload_from_durable_identity(self):
        kwargs = {
            "repository": "owner/projects",
            "branch": "generated-projects/order_42_abcdef",
            "root_dir": "generated_projects/order_42_abcdef",
            "attempt": 1,
            "source_commit_sha": "a" * 40,
            "files": self.files,
        }
        fingerprint, _ = sandbox_repair_fingerprint(**kwargs)
        operation_key = sandbox_repair_operation_key(
            kwargs["root_dir"], kwargs["branch"], kwargs["attempt"]
        )
        restored = restore_sandbox_repair_payload(
            repository=kwargs["repository"],
            branch=kwargs["branch"],
            root_dir=kwargs["root_dir"],
            attempt=kwargs["attempt"],
            source_commit_sha=kwargs["source_commit_sha"],
            snapshot=serialize_sandbox_repair_files(self.files),
            expected_operation_key=operation_key,
            expected_fingerprint=fingerprint,
        )
        self.assertEqual(restored["files"], self.files)
        self.assertEqual(restored["operation_key"], operation_key)
        self.assertEqual(restored["request_fingerprint"], fingerprint)
        self.assertEqual(restored["source_commit_sha"], kwargs["source_commit_sha"])

    def test_restart_rejects_changed_identity_or_corrupted_snapshot(self):
        kwargs = {
            "repository": "owner/projects",
            "branch": "generated-projects/order_42_abcdef",
            "root_dir": "generated_projects/order_42_abcdef",
            "attempt": 1,
            "source_commit_sha": "a" * 40,
            "files": self.files,
        }
        fingerprint, _ = sandbox_repair_fingerprint(**kwargs)
        operation_key = sandbox_repair_operation_key(
            kwargs["root_dir"], kwargs["branch"], kwargs["attempt"]
        )
        common = {
            "repository": kwargs["repository"],
            "branch": kwargs["branch"],
            "root_dir": kwargs["root_dir"],
            "attempt": kwargs["attempt"],
            "source_commit_sha": kwargs["source_commit_sha"],
            "snapshot": serialize_sandbox_repair_files(self.files),
            "expected_operation_key": operation_key,
            "expected_fingerprint": fingerprint,
        }
        invalid = (
            {**common, "expected_operation_key": operation_key + ":other"},
            {**common, "expected_fingerprint": "sha256:" + "0" * 64},
            {**common, "source_commit_sha": "b" * 40},
            {**common, "snapshot": "not-json"},
        )
        for payload in invalid:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                restore_sandbox_repair_payload(**payload)


    def test_prepare_persists_complete_attempt_identity_before_provider_io(self):
        plan = prepare_sandbox_repair_payload(
            repository="owner/projects",
            branch="generated-projects/order_42_abcdef",
            root_dir="generated_projects/order_42_abcdef",
            previous_attempt=0,
            source_commit_sha="a" * 40,
            files=self.files,
        )
        self.assertEqual(plan["attempt"], 1)
        self.assertEqual(plan["operation_key"], "github_publish:generated_projects/order_42_abcdef:generated-projects/order_42_abcdef:repair:1")
        restored_files = deserialize_sandbox_repair_files(plan["files_json"])
        self.assertEqual(restored_files, self.files)
        self.assertEqual(plan["request_fingerprint"][:7], "sha256:")

    def test_prepare_rejects_exhausted_attempt_budget(self):
        with self.assertRaises(ValueError):
            prepare_sandbox_repair_payload(
                repository="owner/projects",
                branch="generated-projects/order_42_abcdef",
                root_dir="generated_projects/order_42_abcdef",
                previous_attempt=MAX_SANDBOX_REPAIR_ATTEMPTS,
                source_commit_sha="a" * 40,
                files=self.files,
            )

    def test_order_state_validation_rejects_partial_or_missing_fingerprint(self):
        from types import SimpleNamespace
        pristine = SimpleNamespace(sandbox_repair_attempt=0)
        self.assertIsNone(validate_sandbox_repair_order_state(pristine, repository="owner/projects"))
        fingerprint_only = SimpleNamespace(
            sandbox_repair_attempt=0,
            sandbox_repair_publish_fingerprint="sha256:" + "f" * 64,
        )
        with self.assertRaisesRegex(ValueError, "Pristine sandbox repair state"):
            validate_sandbox_repair_order_state(fingerprint_only, repository="owner/projects")
        diagnostics_without_snapshot = SimpleNamespace(
            sandbox_repair_attempt=0,
            sandbox_diagnostic_artifact_id=17,
            sandbox_diagnostic_source_commit_sha="a" * 40,
            sandbox_diagnostic_workflow_run_id=23,
            sandbox_diagnostic_run_attempt=1,
            sandbox_diagnostic_exit_code=1,
            sandbox_diagnostic_tail="ModuleNotFoundError: discord",
            sandbox_diagnostic_truncated=False,
        )
        with self.assertRaisesRegex(ValueError, "without a durable repair snapshot"):
            validate_sandbox_repair_order_state(
                diagnostics_without_snapshot, repository="owner/projects"
            )
        partial = SimpleNamespace(
            sandbox_repair_attempt=1,
            sandbox_repair_operation_key="op",
            sandbox_repair_files_json="{}",
            sandbox_repair_source_commit_sha="a" * 40,
            sandbox_repair_commit_sha=None,
            sandbox_repair_request_fingerprint=None,
        )
        with self.assertRaises(ValueError):
            validate_sandbox_repair_order_state(partial, repository="owner/projects")



    def test_order_state_validation_rejects_repair_commit_equal_to_source(self):
        from types import SimpleNamespace
        plan = prepare_sandbox_repair_payload(
            repository="owner/projects",
            branch="generated-projects/order_42_abcdef",
            root_dir="generated_projects/order_42_abcdef",
            previous_attempt=0,
            source_commit_sha="a" * 40,
            files=self.files,
        )
        order = SimpleNamespace(
            sandbox_repair_attempt=plan["attempt"],
            sandbox_repair_operation_key=plan["operation_key"],
            sandbox_repair_files_json=plan["files_json"],
            sandbox_repair_source_commit_sha=plan["source_commit_sha"],
            sandbox_repair_commit_sha="a" * 40,
            sandbox_repair_request_fingerprint=plan["request_fingerprint"],
            project_branch="generated-projects/order_42_abcdef",
            project_repo_path="generated_projects/order_42_abcdef",
            project_commit_sha="a" * 40,
        )
        with self.assertRaisesRegex(ValueError, "must differ from its source"):
            validate_sandbox_repair_order_state(order, repository="owner/projects")

    def test_order_state_validation_rejects_stale_order_project_commit(self):
        from types import SimpleNamespace
        plan = prepare_sandbox_repair_payload(
            repository="owner/projects",
            branch="generated-projects/order_42_abcdef",
            root_dir="generated_projects/order_42_abcdef",
            previous_attempt=0,
            source_commit_sha="a" * 40,
            files=self.files,
        )
        order = SimpleNamespace(
            sandbox_repair_attempt=plan["attempt"],
            sandbox_repair_operation_key=plan["operation_key"],
            sandbox_repair_files_json=plan["files_json"],
            sandbox_repair_source_commit_sha=plan["source_commit_sha"],
            sandbox_repair_commit_sha=None,
            sandbox_repair_request_fingerprint=plan["request_fingerprint"],
            project_branch="generated-projects/order_42_abcdef",
            project_repo_path="generated_projects/order_42_abcdef",
            project_commit_sha="b" * 40,
        )
        with self.assertRaisesRegex(ValueError, "does not match the order project commit"):
            validate_sandbox_repair_order_state(order, repository="owner/projects")

    def test_publish_fingerprint_binds_exact_output_and_operation_identity(self):
        common = {
            "repository": "owner/projects",
            "branch": "generated-projects/order_42_abcdef",
            "root_dir": "generated_projects/order_42_abcdef",
            "attempt": 1,
            "source_commit_sha": "a" * 40,
        }
        first, _ = sandbox_repair_publish_fingerprint(files=self.files, **common)
        changed = {**self.files, "main.py": "print('different output')\\n"}
        second, _ = sandbox_repair_publish_fingerprint(files=changed, **common)
        changed_source, _ = sandbox_repair_publish_fingerprint(
            files=self.files, **{**common, "source_commit_sha": "b" * 40}
        )
        self.assertNotEqual(first, second)
        self.assertNotEqual(first, changed_source)
        self.assertTrue(first.startswith("sha256:"))

    def test_order_state_rejects_output_tampering_and_missing_publish_fingerprint(self):
        from types import SimpleNamespace
        plan = prepare_sandbox_repair_payload(
            repository="owner/projects",
            branch="generated-projects/order_42_abcdef",
            root_dir="generated_projects/order_42_abcdef",
            previous_attempt=0,
            source_commit_sha="a" * 40,
            files=self.files,
        )
        repaired = {
            "main.py": "print('repaired')\\n",
            "requirements.txt": "discord.py\\n",
        }
        publish_fp, _ = sandbox_repair_publish_fingerprint(
            repository="owner/projects",
            branch="generated-projects/order_42_abcdef",
            root_dir="generated_projects/order_42_abcdef",
            attempt=plan["attempt"],
            source_commit_sha=plan["source_commit_sha"],
            files=repaired,
        )
        base = dict(
            sandbox_repair_attempt=plan["attempt"],
            sandbox_repair_operation_key=plan["operation_key"],
            sandbox_repair_files_json=plan["files_json"],
            sandbox_repair_output_files_json=serialize_sandbox_repair_files(repaired),
            sandbox_repair_source_commit_sha=plan["source_commit_sha"],
            sandbox_repair_commit_sha=None,
            sandbox_repair_request_fingerprint=plan["request_fingerprint"],
            sandbox_repair_publish_fingerprint=publish_fp,
            project_branch="generated-projects/order_42_abcdef",
            project_repo_path="generated_projects/order_42_abcdef",
            project_commit_sha="a" * 40,
        )
        self.assertEqual(
            validate_sandbox_repair_order_state(SimpleNamespace(**base), repository="owner/projects")["publish_fingerprint"],
            publish_fp,
        )
        tampered = {**repaired, "main.py": "print('tampered')\\n"}
        with self.assertRaisesRegex(ValueError, "publish fingerprint"):
            validate_sandbox_repair_order_state(
                SimpleNamespace(**{**base, "sandbox_repair_output_files_json": serialize_sandbox_repair_files(tampered)}),
                repository="owner/projects",
            )
        with self.assertRaisesRegex(ValueError, "no valid publish fingerprint"):
            validate_sandbox_repair_order_state(
                SimpleNamespace(**{**base, "sandbox_repair_publish_fingerprint": None}),
                repository="owner/projects",
            )

    def test_legacy_repair_state_without_output_remains_compatible(self):
        from types import SimpleNamespace
        plan = prepare_sandbox_repair_payload(
            repository="owner/projects",
            branch="generated-projects/order_42_abcdef",
            root_dir="generated_projects/order_42_abcdef",
            previous_attempt=0,
            source_commit_sha="a" * 40,
            files=self.files,
        )
        order = SimpleNamespace(
            sandbox_repair_attempt=plan["attempt"],
            sandbox_repair_operation_key=plan["operation_key"],
            sandbox_repair_files_json=plan["files_json"],
            sandbox_repair_source_commit_sha=plan["source_commit_sha"],
            sandbox_repair_commit_sha=None,
            sandbox_repair_request_fingerprint=plan["request_fingerprint"],
            sandbox_repair_output_files_json=None,
            sandbox_repair_publish_fingerprint=None,
            project_branch="generated-projects/order_42_abcdef",
            project_repo_path="generated_projects/order_42_abcdef",
            project_commit_sha="a" * 40,
        )
        restored = validate_sandbox_repair_order_state(order, repository="owner/projects")
        self.assertIsNone(restored["output_files"])
        self.assertIsNone(restored["publish_fingerprint"])

    def test_order_state_restores_exact_sandbox_diagnostics_for_restart(self):
        from types import SimpleNamespace
        plan = prepare_sandbox_repair_payload(
            repository="owner/projects",
            branch="generated-projects/order_42_abcdef",
            root_dir="generated_projects/order_42_abcdef",
            previous_attempt=0,
            source_commit_sha="a" * 40,
            files=self.files,
        )
        order = SimpleNamespace(
            sandbox_repair_attempt=plan["attempt"],
            sandbox_repair_operation_key=plan["operation_key"],
            sandbox_repair_files_json=plan["files_json"],
            sandbox_repair_source_commit_sha=plan["source_commit_sha"],
            sandbox_repair_commit_sha=None,
            sandbox_repair_request_fingerprint=plan["request_fingerprint"],
            sandbox_repair_output_files_json=None,
            sandbox_repair_publish_fingerprint=None,
            project_branch="generated-projects/order_42_abcdef",
            project_repo_path="generated_projects/order_42_abcdef",
            project_commit_sha="a" * 40,
            sandbox_diagnostic_artifact_id=17,
            sandbox_diagnostic_source_commit_sha="a" * 40,
            sandbox_diagnostic_workflow_run_id=23,
            sandbox_diagnostic_run_attempt=2,
            sandbox_diagnostic_exit_code=1,
            sandbox_diagnostic_tail="RuntimeError: missing dependency",
            sandbox_diagnostic_truncated=False,
            sandbox_repair_diagnostic_fingerprint=sandbox_repair_diagnostic_fingerprint({
                "exit_code": 1, "diagnostic_tail": "RuntimeError: missing dependency",
            }),
        )
        restored = validate_sandbox_repair_order_state(order, repository="owner/projects")
        self.assertEqual(restored["diagnostic"]["artifact_id"], 17)
        self.assertEqual(restored["diagnostic"]["workflow_run_id"], 23)
        self.assertEqual(restored["diagnostic"]["run_attempt"], 2)
        self.assertEqual(restored["diagnostic"]["source_commit_sha"], "a" * 40)
        self.assertEqual(restored["diagnostic"]["diagnostic_tail"], "RuntimeError: missing dependency")
        repair_context = build_sandbox_repair_context(
            source_commit_sha=restored["source_commit_sha"],
            files=restored["files"],
            diagnostic=restored["diagnostic"],
        )
        self.assertEqual(repair_context["files"], self.files)
        self.assertEqual(repair_context["commit_sha"], "a" * 40)
        self.assertEqual(
            repair_context["diagnostic"]["workflow_run_id"], 23
        )

    def test_order_state_rejects_partial_or_mismatched_persisted_diagnostics(self):
        from types import SimpleNamespace
        plan = prepare_sandbox_repair_payload(
            repository="owner/projects",
            branch="generated-projects/order_42_abcdef",
            root_dir="generated_projects/order_42_abcdef",
            previous_attempt=0,
            source_commit_sha="a" * 40,
            files=self.files,
        )
        base = dict(
            sandbox_repair_attempt=plan["attempt"],
            sandbox_repair_operation_key=plan["operation_key"],
            sandbox_repair_files_json=plan["files_json"],
            sandbox_repair_source_commit_sha=plan["source_commit_sha"],
            sandbox_repair_commit_sha=None,
            sandbox_repair_request_fingerprint=plan["request_fingerprint"],
            sandbox_repair_output_files_json=None,
            sandbox_repair_publish_fingerprint=None,
            project_branch="generated-projects/order_42_abcdef",
            project_repo_path="generated_projects/order_42_abcdef",
            project_commit_sha="a" * 40,
            sandbox_diagnostic_artifact_id=17,
            sandbox_diagnostic_source_commit_sha="a" * 40,
            sandbox_diagnostic_workflow_run_id=23,
            sandbox_diagnostic_run_attempt=1,
            sandbox_diagnostic_exit_code=1,
            sandbox_diagnostic_tail="failure",
            sandbox_diagnostic_truncated=False,
        )
        invalid = (
            {**base, "sandbox_diagnostic_source_commit_sha": "b" * 40},
            {**base, "sandbox_diagnostic_truncated": True},
            {**base, "sandbox_diagnostic_tail": None},
            {**base, "sandbox_diagnostic_artifact_id": 0},
            {**base, "sandbox_diagnostic_artifact_id": False},
            {**base, "sandbox_diagnostic_source_commit_sha": False},
            {**base, "sandbox_diagnostic_workflow_run_id": False},
            {**base, "sandbox_diagnostic_run_attempt": False},
            {**base, "sandbox_diagnostic_exit_code": False},
            {**base, "sandbox_diagnostic_tail": False},
            {**base, "sandbox_diagnostic_artifact_id": True},
            {**base, "sandbox_diagnostic_workflow_run_id": True},
            {**base, "sandbox_diagnostic_run_attempt": True},
            {**base, "sandbox_diagnostic_exit_code": True},
            {**base, "sandbox_diagnostic_tail": "x" * 8_001},
            {**base, "sandbox_diagnostic_tail": "bad\x00log"},
        )
        for values in invalid:
            with self.subTest(values=values), self.assertRaisesRegex(ValueError, "diagnostics"):
                validate_sandbox_repair_order_state(
                    SimpleNamespace(**values), repository="owner/projects"
                )

    def test_order_state_validation_restores_exact_repaired_output_snapshot(self):
        from types import SimpleNamespace
        plan = prepare_sandbox_repair_payload(
            repository="owner/projects",
            branch="generated-projects/order_42_abcdef",
            root_dir="generated_projects/order_42_abcdef",
            previous_attempt=0,
            source_commit_sha="a" * 40,
            files=self.files,
        )
        repaired_files = {
            "main.py": "import discord\\nprint('repaired')\\n",
            "requirements.txt": "discord.py\\n",
        }
        order = SimpleNamespace(
            sandbox_repair_attempt=plan["attempt"],
            sandbox_repair_operation_key=plan["operation_key"],
            sandbox_repair_files_json=plan["files_json"],
            sandbox_repair_output_files_json=serialize_sandbox_repair_files(repaired_files),
            sandbox_repair_publish_fingerprint=sandbox_repair_publish_fingerprint(
                repository="owner/projects",
                branch="generated-projects/order_42_abcdef",
                root_dir="generated_projects/order_42_abcdef",
                attempt=plan["attempt"],
                source_commit_sha=plan["source_commit_sha"],
                files=repaired_files,
            )[0],
            sandbox_repair_source_commit_sha=plan["source_commit_sha"],
            sandbox_repair_commit_sha=None,
            sandbox_repair_request_fingerprint=plan["request_fingerprint"],
            project_branch="generated-projects/order_42_abcdef",
            project_repo_path="generated_projects/order_42_abcdef",
            project_commit_sha="a" * 40,
        )
        restored = validate_sandbox_repair_order_state(order, repository="owner/projects")
        self.assertEqual(restored["phase"], "prepared")
        self.assertEqual(restored["files"], self.files)
        self.assertEqual(restored["output_files"], repaired_files)

    def test_order_state_validation_rejects_malformed_repaired_output_snapshot(self):
        from types import SimpleNamespace
        plan = prepare_sandbox_repair_payload(
            repository="owner/projects",
            branch="generated-projects/order_42_abcdef",
            root_dir="generated_projects/order_42_abcdef",
            previous_attempt=0,
            source_commit_sha="a" * 40,
            files=self.files,
        )
        order = SimpleNamespace(
            sandbox_repair_attempt=plan["attempt"],
            sandbox_repair_operation_key=plan["operation_key"],
            sandbox_repair_files_json=plan["files_json"],
            sandbox_repair_output_files_json='{"schema_version":1,"files":{"main.py":"unsafe"}}',
            sandbox_repair_source_commit_sha=plan["source_commit_sha"],
            sandbox_repair_commit_sha=None,
            sandbox_repair_request_fingerprint=plan["request_fingerprint"],
            project_branch="generated-projects/order_42_abcdef",
            project_repo_path="generated_projects/order_42_abcdef",
            project_commit_sha="a" * 40,
        )
        with self.assertRaises(ValueError):
            validate_sandbox_repair_order_state(order, repository="owner/projects")

    def test_order_state_validation_restores_prepared_and_published_phases(self):
        from types import SimpleNamespace
        plan = prepare_sandbox_repair_payload(
            repository="owner/projects",
            branch="generated-projects/order_42_abcdef",
            root_dir="generated_projects/order_42_abcdef",
            previous_attempt=0,
            source_commit_sha="a" * 40,
            files=self.files,
        )
        repaired_files = {
            "main.py": "print('repaired')\\n",
            "requirements.txt": "discord.py\\n",
        }
        order = SimpleNamespace(
            sandbox_repair_attempt=plan["attempt"],
            sandbox_repair_operation_key=plan["operation_key"],
            sandbox_repair_files_json=plan["files_json"],
            sandbox_repair_output_files_json=serialize_sandbox_repair_files(repaired_files),
            sandbox_repair_publish_fingerprint=sandbox_repair_publish_fingerprint(
                repository="owner/projects",
                branch="generated-projects/order_42_abcdef",
                root_dir="generated_projects/order_42_abcdef",
                attempt=plan["attempt"],
                source_commit_sha=plan["source_commit_sha"],
                files=repaired_files,
            )[0],
            sandbox_repair_source_commit_sha=plan["source_commit_sha"],
            sandbox_repair_commit_sha=None,
            sandbox_repair_request_fingerprint=plan["request_fingerprint"],
            project_branch="generated-projects/order_42_abcdef",
            project_repo_path="generated_projects/order_42_abcdef",
            project_commit_sha="a" * 40,
        )
        prepared = validate_sandbox_repair_order_state(order, repository="owner/projects")
        self.assertEqual(prepared["phase"], "prepared")
        self.assertEqual(prepared["files"], self.files)
        order.sandbox_repair_commit_sha = "b" * 40
        order.project_commit_sha = "b" * 40
        published = validate_sandbox_repair_order_state(order, repository="owner/projects")
        self.assertEqual(published["phase"], "published")
        self.assertEqual(published["commit_sha"], "b" * 40)
        order.sandbox_repair_output_files_json = None
        order.sandbox_repair_publish_fingerprint = None
        with self.assertRaisesRegex(ValueError, "no exact durable output snapshot"):
            validate_sandbox_repair_order_state(order, repository="owner/projects")



    def test_sanitizes_json_and_environment_style_secret_assignments(self):
        raw = (
            '{"api_key": "generic-api,secret", '
            '"AWS_SECRET_ACCESS_KEY": "generic-aws-secret", '
            '"GEMINI_API_KEY": "generic-gemini-secret"} '
            'GROQ_API_KEY=generic-groq-secret'
            + r', "escaped_quote_api_key": "prefix\"escaped-quote-secret"'
            + r', "escaped_path_secret": "prefix\\escaped-backslash-secret"'
            + r", 'escaped_single_api_key': 'prefix\'escaped-single-quote-secret'"
        )
        safe = sanitize_sandbox_diagnostic_tail(raw)
        for secret in (
            "generic-api,secret",
            "generic-aws-secret",
            "generic-gemini-secret",
            "generic-groq-secret",
            "escaped-quote-secret",
            "escaped-single-quote-secret",
            "escaped-backslash-secret",
        ):
            with self.subTest(secret=secret):
                self.assertNotIn(secret, safe)
        self.assertIn('"api_key": "[REDACTED]"', safe)
        self.assertIn('"AWS_SECRET_ACCESS_KEY": "[REDACTED]"', safe)


if __name__ == "__main__":
    unittest.main()
