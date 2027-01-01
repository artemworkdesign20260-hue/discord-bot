import unittest

from isolated_generated_project_qa import (
    IsolatedQAUnavailable,
    artifact_sha256,
    run_isolated_generated_project_qa,
    verify_isolated_qa_result,
)


class IsolatedGeneratedProjectQATests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.files = {
            "main.py": "print('hello')\n",
            "requirements.txt": "discord.py==2.7.1\n",
        }

    def valid_proof(self):
        return {
            "status": "PASSED",
            "job_id": "qa-job-123",
            "qa_profile": "discord-offline-v1",
            "artifact_sha256": artifact_sha256(self.files),
            "worker_isolation_confirmed": True,
            "checks_passed": True,
            "health_check_passed": True,
            "cleanup_succeeded": True,
        }

    def test_artifact_digest_is_stable_and_order_independent(self):
        reordered = dict(reversed(list(self.files.items())))
        self.assertEqual(artifact_sha256(self.files), artifact_sha256(reordered))

    def test_rejects_case_collisions_and_file_directory_conflicts(self):
        for files in (
            {"Readme.md": "one", "README.md": "two"},
            {"config.py": "file", "config.py/settings.json": "{}"},
            {"config.py/settings.json": "{}", "config.py": "file"},
            {"Config.py": "file", "config.py/settings.json": "{}"},
        ):
            with self.subTest(files=files):
                with self.assertRaises(ValueError):
                    artifact_sha256(files)

    def test_oversized_content_is_rejected_before_utf8_encoding(self):
        from isolated_generated_project_qa import MAX_ARTIFACT_FILE_BYTES

        class OversizedWithoutEncoding(str):
            def encode(self, *args, **kwargs):
                raise AssertionError("oversized content must be rejected before encoding")

        content = OversizedWithoutEncoding("x" * (MAX_ARTIFACT_FILE_BYTES + 1))
        with self.assertRaisesRegex(ValueError, "oversized file"):
            artifact_sha256({"large.bin": content})

    def test_rejects_artifacts_exceeding_resource_limits(self):
        from isolated_generated_project_qa import (
            MAX_ARTIFACT_FILES,
            MAX_ARTIFACT_FILE_BYTES,
            MAX_ARTIFACT_PATH_BYTES,
            MAX_ARTIFACT_TOTAL_BYTES,
        )
        with self.assertRaisesRegex(ValueError, "too many files"):
            artifact_sha256({f"f{index}.txt": "" for index in range(MAX_ARTIFACT_FILES + 1)})
        with self.assertRaisesRegex(ValueError, "overlong path"):
            artifact_sha256({("a" * (MAX_ARTIFACT_PATH_BYTES + 1)): ""})
        with self.assertRaisesRegex(ValueError, "oversized file"):
            artifact_sha256({"large.bin": "x" * (MAX_ARTIFACT_FILE_BYTES + 1)})
        with self.assertRaisesRegex(ValueError, "total size limit"):
            artifact_sha256({
                f"{index}.bin": "x" * MAX_ARTIFACT_FILE_BYTES
                for index in range(9)
            })

    def test_rejects_unicode_format_controls_in_paths(self):
        for filename in ("folder/\u202efile.py", "folder/\u2066main.py"):
            with self.subTest(filename=filename):
                with self.assertRaisesRegex(ValueError, "invalid path"):
                    artifact_sha256({filename: "pass"})

    def test_artifact_digest_changes_when_any_file_changes(self):
        changed = dict(self.files)
        changed["main.py"] += "# changed\n"
        self.assertNotEqual(artifact_sha256(self.files), artifact_sha256(changed))

    def test_rejects_non_string_paths_before_sorting(self):
        for files in (
            {1: "not-a-path", "main.py": "pass"},
            {None: "not-a-path"},
        ):
            with self.subTest(files=files):
                with self.assertRaisesRegex(ValueError, "invalid path"):
                    artifact_sha256(files)

    def test_rejects_invalid_unicode_in_paths_and_contents(self):
        for files in (
            {"bad" + chr(0xD800) + ".py": "pass"},
            {"main.py": "bad" + chr(0xDFFF)},
        ):
            with self.subTest(files=files):
                with self.assertRaisesRegex(ValueError, "invalid Unicode"):
                    artifact_sha256(files)

    def test_rejects_empty_artifact_and_unsafe_paths(self):
        for files in (
            {},
            {"../escape.py": "pass"},
            {"/absolute.py": "pass"},
            {"folder\\escape.py": "pass"},
            {"folder//file.py": "pass"},
            {"C:/outside.py": "pass"},
            {"folder\x00name.py": "pass"},
            {"folder\x01name.py": "pass"},
            {"folder/trailing./file.py": "pass"},
            {"folder/CON.txt": "pass"},
            {"cafe\u0301.py": "pass"},
        ):
            with self.subTest(files=files):
                with self.assertRaises(ValueError):
                    artifact_sha256(files)

    async def test_missing_isolated_runner_fails_closed(self):
        with self.assertRaises(IsolatedQAUnavailable):
            await run_isolated_generated_project_qa(self.files, platform="Discord")

    def test_structurally_valid_boolean_claims_never_authorize_publication(self):
        # A caller can fabricate every boolean in this mapping. Until an
        # authenticated receipt verifier exists, even a shape/digest-valid
        # result must remain fail-closed.
        with self.assertRaisesRegex(IsolatedQAUnavailable, "Authenticated Worker"):
            verify_isolated_qa_result(self.files, self.valid_proof())

    def test_rejects_proof_for_different_artifact(self):
        proof = self.valid_proof()
        proof["artifact_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "digest"):
            verify_isolated_qa_result(self.files, proof)

    def test_rejects_pass_without_confirmed_cleanup(self):
        proof = self.valid_proof()
        proof["cleanup_succeeded"] = False
        with self.assertRaisesRegex(ValueError, "cleanup_succeeded"):
            verify_isolated_qa_result(self.files, proof)

    def test_rejects_pass_without_health_check(self):
        proof = self.valid_proof()
        proof["health_check_passed"] = False
        with self.assertRaisesRegex(ValueError, "health_check_passed"):
            verify_isolated_qa_result(self.files, proof)

    def test_rejects_unexpected_or_secret_fields_in_qa_proof(self):
        proof = self.valid_proof()
        proof["discord_token"] = "must-not-be-returned"
        with self.assertRaisesRegex(ValueError, "unsupported fields"):
            verify_isolated_qa_result(self.files, proof)

    def test_rejects_unsupported_qa_profile(self):
        proof = self.valid_proof()
        proof["qa_profile"] = "discord-live"
        with self.assertRaisesRegex(ValueError, "profile"):
            verify_isolated_qa_result(self.files, proof)

    def test_rejects_pass_without_confirmed_isolation(self):
        proof = self.valid_proof()
        proof["worker_isolation_confirmed"] = False
        with self.assertRaisesRegex(ValueError, "worker_isolation_confirmed"):
            verify_isolated_qa_result(self.files, proof)


if __name__ == "__main__":
    unittest.main()
